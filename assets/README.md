# Assets Folder

This folder contains application icons and images.

## Optional Custom Icon

**File**: `icon.png`

**Requirements**:
- **Format**: PNG (with transparency support)
- **Size**: 256x256 pixels (will be automatically scaled for different uses)
- **Background**: Transparent or solid color
- **Content**: Your custom icon image

## Usage

The icon is used for:
1. **Window icon** - Shows in taskbar and title bar
2. **System tray icon** - Shows in notification area

Executable packaging is not implemented here; replacing the PNG affects the
running window and tray only.

## How to Add Your Icon

1. Prepare your icon as a 256x256 PNG file
2. Name it exactly: `icon.png`
3. Place it in this `assets/` folder
4. Restart the application

If `icon.png` is not found, the window uses the platform default and the tray
uses a fallback colored square.
