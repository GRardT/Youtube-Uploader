"""Transactional persistence for safety-hardened upload jobs."""

import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime


TERMINAL_PHASES = frozenset({'completed', 'duplicate', 'abandoned'})
REVIEW_PHASE = 'review_required'


class UploadJobStoreError(Exception):
    """Raised when durable upload-job state cannot be trusted."""


class UploadJobStore:
    """Owns the SQLite upload journal and its transactional transitions."""

    _UPDATABLE_FIELDS = frozenset({
        'marker_path', 'claimed_marker_path', 'source_size', 'source_mtime_ns',
        'sha256', 'md5', 'staging_path', 'privacy_status', 'playlist_id',
        'category', 'resumable_uri', 'video_id', 'playlist_item_id',
        'archive_path', 'attempt_count', 'remote_check_failures',
        'source_claim_path', 'next_action_at', 'last_error',
    })

    def __init__(self, filepath, logger=None):
        self.filepath = os.path.abspath(filepath)
        self.logger = logger
        self._lock = threading.RLock()
        self._connection = None
        self.was_created = not os.path.exists(self.filepath)
        self._open()

    def _log(self, message):
        if self.logger:
            self.logger(message)

    @staticmethod
    def _now():
        return datetime.now().isoformat()

    @contextmanager
    def _transaction(self):
        """Owns one non-nested immediate transaction and preserves its errors."""
        with self._lock:
            self._connection.execute('BEGIN IMMEDIATE')
            try:
                yield
                self._connection.execute('COMMIT')
            except BaseException:
                try:
                    self._connection.execute('ROLLBACK')
                except BaseException:
                    pass
                raise

    def _open(self):
        directory = os.path.dirname(self.filepath)
        if directory:
            os.makedirs(directory, exist_ok=True)

        connection = None
        try:
            connection = sqlite3.connect(
                self.filepath,
                timeout=30,
                isolation_level=None,
                check_same_thread=False,
            )
            connection.row_factory = sqlite3.Row
            connection.execute('PRAGMA foreign_keys = ON')
            connection.execute('PRAGMA synchronous = FULL')

            if not self.was_created:
                result = connection.execute('PRAGMA integrity_check').fetchone()
                if not result or result[0] != 'ok':
                    raise UploadJobStoreError(
                        f"Upload job database integrity check failed: {result[0] if result else 'no result'}"
                    )

            connection.execute('PRAGMA journal_mode = WAL')
            self._connection = connection
            self._create_schema()
        except BaseException as error:
            if connection:
                try:
                    connection.close()
                except BaseException:
                    pass
            if self._connection is connection:
                self._connection = None
            if not isinstance(error, Exception):
                raise
            if isinstance(error, UploadJobStoreError):
                raise
            raise UploadJobStoreError(
                f"Could not initialize upload job database {self.filepath}: {error}"
            ) from error

    def _create_schema(self):
        schema = """
        CREATE TABLE IF NOT EXISTS upload_jobs (
            job_id TEXT PRIMARY KEY,
            source_path TEXT NOT NULL,
            origin TEXT NOT NULL,
            marker_path TEXT,
            claimed_marker_path TEXT,
            source_size INTEGER,
            source_mtime_ns INTEGER,
            sha256 TEXT,
            md5 TEXT,
            staging_path TEXT,
            phase TEXT NOT NULL,
            privacy_status TEXT,
            playlist_id TEXT,
            category TEXT,
            resumable_uri TEXT,
            video_id TEXT,
            playlist_item_id TEXT,
            archive_path TEXT,
            source_claim_path TEXT,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            remote_check_failures INTEGER NOT NULL DEFAULT 0,
            next_action_at TEXT,
            last_error TEXT,
            lease_owner TEXT,
            lease_expires_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        DROP INDEX IF EXISTS idx_upload_jobs_active_source;
        CREATE UNIQUE INDEX idx_upload_jobs_active_source
        ON upload_jobs(source_path)
        WHERE phase NOT IN ('completed', 'duplicate', 'abandoned');

        CREATE INDEX IF NOT EXISTS idx_upload_jobs_phase_created
        ON upload_jobs(phase, created_at);

        CREATE TABLE IF NOT EXISTS upload_job_events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL,
            phase TEXT NOT NULL,
            message TEXT,
            details_json TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(job_id) REFERENCES upload_jobs(job_id)
        );

        CREATE TABLE IF NOT EXISTS upload_fingerprints (
            fingerprint_id INTEGER PRIMARY KEY AUTOINCREMENT,
            sha256 TEXT,
            md5 TEXT,
            filename TEXT NOT NULL,
            video_id TEXT,
            completed_at TEXT NOT NULL,
            job_id TEXT,
            UNIQUE(sha256),
            UNIQUE(md5)
        );

        CREATE TABLE IF NOT EXISTS upload_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS upload_execution_leases (
            lease_name TEXT PRIMARY KEY,
            lease_owner TEXT,
            lease_expires_at TEXT
        );

        INSERT OR IGNORE INTO upload_execution_leases(
            lease_name, lease_owner, lease_expires_at
        ) VALUES ('upload-executor', NULL, NULL);

        PRAGMA user_version = 2;
        """
        with self._lock:
            self._connection.executescript(schema)
            columns = {
                row['name']
                for row in self._connection.execute('PRAGMA table_info(upload_jobs)')
            }
            if 'lease_owner' not in columns:
                self._connection.execute(
                    'ALTER TABLE upload_jobs ADD COLUMN lease_owner TEXT'
                )
            if 'lease_expires_at' not in columns:
                self._connection.execute(
                    'ALTER TABLE upload_jobs ADD COLUMN lease_expires_at TEXT'
                )
            if 'source_claim_path' not in columns:
                self._connection.execute(
                    'ALTER TABLE upload_jobs ADD COLUMN source_claim_path TEXT'
                )

    def close(self):
        with self._lock:
            if self._connection:
                self._connection.close()
                self._connection = None

    def integrity_check(self):
        with self._lock:
            row = self._connection.execute('PRAGMA integrity_check').fetchone()
            return bool(row and row[0] == 'ok')

    def get_meta(self, key):
        with self._lock:
            row = self._connection.execute(
                'SELECT value FROM upload_meta WHERE key = ?', (key,)
            ).fetchone()
            return row['value'] if row else None

    def set_meta(self, key, value):
        with self._lock, self._connection:
            self._connection.execute(
                'INSERT INTO upload_meta(key, value) VALUES (?, ?) '
                'ON CONFLICT(key) DO UPDATE SET value = excluded.value',
                (key, str(value)),
            )

    def create_or_get_job(
        self,
        source_path,
        origin,
        marker_path=None,
        privacy_status=None,
        playlist_id=None,
        category=None,
    ):
        """Returns active work, or history that already settles this source.

        That is completed history for a now-absent source, or a duplicate
        whose file has not changed since it was checked.
        """
        source_path = os.path.abspath(source_path)
        now = self._now()
        job_id = str(uuid.uuid4())

        with self._transaction():
            existing = self._connection.execute(
                "SELECT * FROM upload_jobs WHERE source_path = ? "
                "AND phase NOT IN ('completed', 'duplicate', 'abandoned') "
                'ORDER BY created_at LIMIT 1',
                (source_path,),
            ).fetchone()
            if existing:
                return dict(existing), False

            # Recovery may have archived a path still present in a batch's
            # cached file list. Resolve it in the same transaction as creation.
            # A present replacement must always take the normal staging path;
            # only an unchanged duplicate skips it, so the queue does not copy
            # and hash the same leftover file on every pass.
            latest = self._connection.execute(
                'SELECT * FROM upload_jobs WHERE source_path = ? '
                'ORDER BY created_at DESC, rowid DESC LIMIT 1',
                (source_path,),
            ).fetchone()
            try:
                source = os.stat(source_path)
            except FileNotFoundError:
                source = None
            if latest and (
                latest['phase'] == 'completed'
                if source is None
                else latest['phase'] == 'duplicate'
                and latest['source_size'] == source.st_size
                and latest['source_mtime_ns'] == source.st_mtime_ns
            ):
                return dict(latest), False

            self._connection.execute(
                """
                INSERT INTO upload_jobs(
                    job_id, source_path, origin, marker_path, phase,
                    privacy_status, playlist_id, category, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'discovered', ?, ?, ?, ?, ?)
                """,
                (
                    job_id, source_path, origin, marker_path, privacy_status,
                    playlist_id, category, now, now,
                ),
            )
            self._insert_event(job_id, 'discovered', 'Upload job created', None, now)

        return self.get_job(job_id), True

    def _insert_event(self, job_id, phase, message, details, created_at=None):
        self._connection.execute(
            """
            INSERT INTO upload_job_events(job_id, phase, message, details_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                job_id,
                phase,
                message,
                json.dumps(details, sort_keys=True) if details is not None else None,
                created_at or self._now(),
            ),
        )

    def transition(
        self,
        job_id,
        phase,
        message=None,
        expected_phases=None,
        lease_owner=None,
        **updates,
    ):
        unknown = set(updates) - self._UPDATABLE_FIELDS
        if unknown:
            raise ValueError(f"Unsupported upload job fields: {sorted(unknown)}")

        now = self._now()
        with self._transaction():
            current = self._connection.execute(
                'SELECT * FROM upload_jobs WHERE job_id = ?', (job_id,)
            ).fetchone()
            if not current:
                raise UploadJobStoreError(f"Upload job not found: {job_id}")
            if expected_phases and current['phase'] not in set(expected_phases):
                raise UploadJobStoreError(
                    f"Job {job_id} is {current['phase']}, expected one of {sorted(expected_phases)}"
                )
            if lease_owner and (
                current['lease_owner'] != lease_owner
                or not current['lease_expires_at']
                or current['lease_expires_at'] <= now
            ):
                raise UploadJobStoreError(
                    f"Job {job_id} execution lease is not held by {lease_owner}"
                )

            assignments = ['phase = ?', 'updated_at = ?']
            values = [phase, now]
            for field, value in updates.items():
                assignments.append(f'{field} = ?')
                values.append(value)
            values.append(job_id)
            self._connection.execute(
                f"UPDATE upload_jobs SET {', '.join(assignments)} WHERE job_id = ?",
                values,
            )
            self._insert_event(job_id, phase, message, updates or None, now)

        return self.get_job(job_id)

    def get_job(self, job_id):
        with self._lock:
            row = self._connection.execute(
                'SELECT * FROM upload_jobs WHERE job_id = ?', (job_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_active_job_for_source(self, source_path):
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM upload_jobs WHERE source_path = ? "
                "AND phase NOT IN ('completed', 'duplicate', 'abandoned') "
                'ORDER BY created_at LIMIT 1',
                (os.path.abspath(source_path),),
            ).fetchone()
            return dict(row) if row else None

    def list_recoverable_jobs(self):
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM upload_jobs WHERE phase NOT IN "
                "('completed', 'duplicate', 'failed', 'abandoned', 'review_required') "
                'ORDER BY created_at'
            ).fetchall()
            return [dict(row) for row in rows]

    def claim_job(self, job_id, owner, lease_expires_at):
        """Atomically acquires an execution lease across application processes."""
        now = self._now()
        with self._transaction():
            job = self._connection.execute(
                'SELECT lease_owner, lease_expires_at FROM upload_jobs WHERE job_id = ?',
                (job_id,),
            ).fetchone()
            if not job:
                raise UploadJobStoreError(f"Upload job not found: {job_id}")
            available = (
                not job['lease_owner']
                or job['lease_owner'] == owner
                or not job['lease_expires_at']
                or job['lease_expires_at'] <= now
            )
            if available:
                self._connection.execute(
                    'UPDATE upload_jobs SET lease_owner = ?, lease_expires_at = ? '
                    'WHERE job_id = ?',
                    (owner, lease_expires_at, job_id),
                )
            return available

    def claim_execution_lease(self, owner, lease_expires_at):
        """Serializes all upload jobs across application processes."""
        now = self._now()
        with self._transaction():
            lease = self._connection.execute(
                "SELECT lease_owner, lease_expires_at FROM upload_execution_leases "
                "WHERE lease_name = 'upload-executor'"
            ).fetchone()
            available = (
                not lease['lease_owner']
                or lease['lease_owner'] == owner
                or not lease['lease_expires_at']
                or lease['lease_expires_at'] <= now
            )
            if available:
                self._connection.execute(
                    "UPDATE upload_execution_leases SET lease_owner = ?, "
                    "lease_expires_at = ? WHERE lease_name = 'upload-executor'",
                    (owner, lease_expires_at),
                )
            return available

    def renew_execution_lease(self, owner, lease_expires_at):
        with self._lock, self._connection:
            cursor = self._connection.execute(
                "UPDATE upload_execution_leases SET lease_expires_at = ? "
                "WHERE lease_name = 'upload-executor' AND lease_owner = ?",
                (lease_expires_at, owner),
            )
            return cursor.rowcount == 1

    def renew_active_leases(self, job_id, owner, lease_expires_at):
        """Atomically validates and extends unexpired global and job leases."""
        now = self._now()
        with self._transaction():
            execution = self._connection.execute(
                "SELECT lease_owner, lease_expires_at FROM upload_execution_leases "
                "WHERE lease_name = 'upload-executor'"
            ).fetchone()
            job = self._connection.execute(
                'SELECT lease_owner, lease_expires_at FROM upload_jobs '
                'WHERE job_id = ?',
                (job_id,),
            ).fetchone()
            valid = bool(
                execution
                and job
                and execution['lease_owner'] == owner
                and execution['lease_expires_at']
                and execution['lease_expires_at'] > now
                and job['lease_owner'] == owner
                and job['lease_expires_at']
                and job['lease_expires_at'] > now
            )
            if valid:
                self._connection.execute(
                    "UPDATE upload_execution_leases SET lease_expires_at = ? "
                    "WHERE lease_name = 'upload-executor' AND lease_owner = ?",
                    (lease_expires_at, owner),
                )
                self._connection.execute(
                    'UPDATE upload_jobs SET lease_expires_at = ? '
                    'WHERE job_id = ? AND lease_owner = ?',
                    (lease_expires_at, job_id, owner),
                )
            return valid

    def release_execution_lease(self, owner):
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE upload_execution_leases SET lease_owner = NULL, "
                "lease_expires_at = NULL WHERE lease_name = 'upload-executor' "
                "AND lease_owner = ?",
                (owner,),
            )

    def renew_job_lease(self, job_id, owner, lease_expires_at):
        with self._lock, self._connection:
            cursor = self._connection.execute(
                'UPDATE upload_jobs SET lease_expires_at = ? '
                'WHERE job_id = ? AND lease_owner = ?',
                (lease_expires_at, job_id, owner),
            )
            return cursor.rowcount == 1

    def release_job(self, job_id, owner):
        with self._lock, self._connection:
            self._connection.execute(
                'UPDATE upload_jobs SET lease_owner = NULL, lease_expires_at = NULL '
                'WHERE job_id = ? AND lease_owner = ?',
                (job_id, owner),
            )

    def list_review_jobs(self):
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM upload_jobs WHERE phase IN ('review_required', 'failed') "
                'ORDER BY updated_at DESC'
            ).fetchall()
            return [dict(row) for row in rows]

    def list_events(self, job_id):
        with self._lock:
            rows = self._connection.execute(
                'SELECT * FROM upload_job_events WHERE job_id = ? ORDER BY event_id',
                (job_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_statistics(self):
        with self._lock:
            phase_rows = self._connection.execute(
                'SELECT phase, COUNT(*) AS count FROM upload_jobs GROUP BY phase'
            ).fetchall()
            fingerprint_count = self._connection.execute(
                'SELECT COUNT(*) FROM upload_fingerprints'
            ).fetchone()[0]
        return {
            'phases': {row['phase']: row['count'] for row in phase_rows},
            'fingerprints': fingerprint_count,
        }

    def backup_to(self, destination):
        """Creates a consistent SQLite backup while the application is running."""
        destination = os.path.abspath(destination)
        os.makedirs(os.path.dirname(destination) or '.', exist_ok=True)
        with self._lock:
            backup_connection = sqlite3.connect(destination)
            try:
                self._connection.backup(backup_connection)
            finally:
                backup_connection.close()

    def is_uploaded(self, sha256=None, md5=None):
        return self.find_fingerprint(sha256=sha256, md5=md5) is not None

    def find_fingerprint(self, sha256=None, md5=None):
        clauses = []
        values = []
        if sha256:
            clauses.append('sha256 = ?')
            values.append(sha256)
        if md5:
            clauses.append('md5 = ?')
            values.append(md5)
        if not clauses:
            return None

        with self._lock:
            row = self._connection.execute(
                f"SELECT * FROM upload_fingerprints WHERE {' OR '.join(clauses)} "
                'ORDER BY CASE WHEN sha256 = ? THEN 0 ELSE 1 END LIMIT 1',
                values + [sha256],
            ).fetchone()
            return dict(row) if row else None

    def record_fingerprint(self, sha256, md5, filename, video_id, job_id=None):
        now = self._now()
        with self._lock, self._connection:
            self._connection.execute(
                """
                INSERT INTO upload_fingerprints(
                    sha256, md5, filename, video_id, completed_at, job_id
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT DO NOTHING
                """,
                (sha256, md5, filename, video_id, now, job_id),
            )

    def count_fingerprints_completed_since(self, started_at):
        """Counts durable upload completions at or after an ISO timestamp."""
        with self._lock:
            return self._connection.execute(
                'SELECT COUNT(*) FROM upload_fingerprints WHERE completed_at >= ?',
                (started_at,),
            ).fetchone()[0]

    def earliest_remote_accept_since(self, started_at):
        """Returns the first time YouTube accepted an upload at or after an ISO timestamp."""
        with self._lock:
            return self._connection.execute(
                """
                SELECT MIN(created_at) FROM upload_job_events
                WHERE phase = 'remote_accepted' AND created_at >= ?
                """,
                (started_at,),
            ).fetchone()[0]

    def mark_workflow_complete(self, job_id, filename, lease_owner=None):
        """Atomically records dedupe identity and enters cleanup_pending."""
        now = self._now()
        with self._transaction():
            job = self._connection.execute(
                'SELECT * FROM upload_jobs WHERE job_id = ?', (job_id,)
            ).fetchone()
            if not job:
                raise UploadJobStoreError(f"Upload job not found: {job_id}")
            if lease_owner and (
                job['lease_owner'] != lease_owner
                or not job['lease_expires_at']
                or job['lease_expires_at'] <= now
            ):
                raise UploadJobStoreError(
                    f"Job {job_id} completion lease is not held by {lease_owner}"
                )
            if job['phase'] not in {'archive_pending', 'cleanup_pending'}:
                raise UploadJobStoreError(
                    f"Cannot complete job {job_id} from phase {job['phase']}"
                )
            if not job['sha256'] or not job['video_id'] or not job['archive_path']:
                raise UploadJobStoreError(
                    f"Job {job_id} lacks verified completion evidence"
                )

            conflict = self._connection.execute(
                'SELECT * FROM upload_fingerprints WHERE sha256 = ? OR md5 = ? '
                'LIMIT 1',
                (job['sha256'], job['md5']),
            ).fetchone()
            if conflict:
                same_completion = (
                    conflict['job_id'] == job_id
                    and conflict['sha256'] == job['sha256']
                    and conflict['video_id'] == job['video_id']
                )
                if not same_completion:
                    raise UploadJobStoreError(
                        f"Job {job_id} completion fingerprint conflicts with "
                        f"completed job {conflict['job_id'] or 'legacy-history'}"
                    )
            else:
                self._connection.execute(
                    """
                    INSERT INTO upload_fingerprints(
                        sha256, md5, filename, video_id, completed_at, job_id
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job['sha256'], job['md5'], filename, job['video_id'],
                        now, job_id,
                    ),
                )
            self._connection.execute(
                "UPDATE upload_jobs SET phase = 'cleanup_pending', "
                "updated_at = ?, last_error = NULL WHERE job_id = ?",
                (now, job_id),
            )
            self._insert_event(
                job_id,
                'cleanup_pending',
                'Remote workflow and verified archive completed',
                {'archive_path': job['archive_path']},
                now,
            )

        return self.get_job(job_id)

    def import_legacy_history(self, history):
        with self._transaction():
            for md5, metadata in history.items():
                self._connection.execute(
                    """
                    INSERT INTO upload_fingerprints(
                        sha256, md5, filename, video_id, completed_at, job_id
                    ) VALUES (NULL, ?, ?, ?, ?, NULL)
                    ON CONFLICT DO NOTHING
                    """,
                    (
                        md5,
                        metadata['filename'],
                        metadata.get('video_id'),
                        metadata.get('upload_date') or self._now(),
                    ),
                )
