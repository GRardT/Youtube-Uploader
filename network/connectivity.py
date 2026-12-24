# =============================================================================
# connectivity.py - Internet Connectivity Checks
# =============================================================================
# Purpose: Shared connectivity helpers for auth flows.
# =============================================================================

import time
import requests


def wait_for_internet(urls, timeout, interval, max_wait, logger=None):
    """
    Waits for stable internet connection before proceeding.

    The function tries multiple URLs to avoid false negatives from
    one service being down or blocked.

    Args:
        urls (list): URLs to test for connectivity
        timeout (int): Seconds to wait for each URL response
        interval (int): Seconds between checks
        max_wait (int): Maximum seconds to wait before giving up
        logger (callable, optional): Function to call for logging messages

    Returns:
        bool: True if internet is available, False if timeout
    """
    log = logger or (lambda message: None)
    log("Waiting for VPN/Internet connectivity...")

    start_time = time.time()

    while time.time() - start_time < max_wait:
        # Try each URL in our connectivity check list
        for url in urls:
            try:
                response = requests.get(url, timeout=timeout)

                # If we get a successful response, we have internet
                if response.status_code == 200:
                    log(f"Internet connectivity detected via {url}")
                    return True

            except requests.RequestException:
                # This URL failed, try the next one
                continue

        # None of the URLs worked, wait and try again
        log(f"Internet not available yet, retrying in {interval}s...")
        time.sleep(interval)

    # Timeout reached without successful connection
    log(f"Internet not available after {max_wait}s")
    return False
