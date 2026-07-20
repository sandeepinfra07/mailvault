#!/bin/bash

# MBOX Setup Script for Google Cloud Storage
# Usage: mbox-setup-gcs.sh <gs://bucket/path/file.mbox> <username> <password>

set -e

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

GCS_URL=$1
USERNAME=$2
PASSWORD=${PASSWORD:-$MBOX_USER_PASSWORD}
TEMP_DIR="/tmp/mbox-downloads"
USER_MANAGER="/usr/local/bin/mbox-user-manager.sh"

if [ -z "$GCS_URL" ] || [ -z "$USERNAME" ] || [ -z "$PASSWORD" ]; then
    echo -e "${RED}Error: Missing parameters${NC}"
    echo "Usage: $0 <gs://bucket/path/file.mbox> <username> <password>"
    exit 1
fi

if [[ ! "$GCS_URL" =~ ^gs:// ]]; then
    echo -e "${RED}Error: Invalid GCS URL. Must start with gs://${NC}"
    exit 1
fi

if ! command -v gsutil &> /dev/null; then
    echo -e "${RED}Error: gsutil is not installed${NC}"
    exit 1
fi

if ! gsutil ls gs:// &> /dev/null; then
    echo -e "${RED}Error: Not authenticated with Google Cloud${NC}"
    exit 1
fi

FILENAME=$(basename "$GCS_URL")
LOCAL_FILE="$TEMP_DIR/$FILENAME"

echo -e "${GREEN}=== MBOX Setup from Google Cloud Storage ===${NC}"
echo -e "${BLUE}GCS URL: $GCS_URL${NC}"
echo -e "${BLUE}Username: $USERNAME${NC}"
echo ""

mkdir -p "$TEMP_DIR"

echo -e "${YELLOW}Checking if file exists in GCS...${NC}"
if ! gsutil ls "$GCS_URL" &> /dev/null; then
    echo -e "${RED}Error: File not found in GCS: $GCS_URL${NC}"
    exit 1
fi

echo -e "${YELLOW}Getting file information...${NC}"
FILE_SIZE=$(gsutil du -s "$GCS_URL" | awk '{print $1}')
FILE_SIZE_HUMAN=$(numfmt --to=iec --from-unit=1 $FILE_SIZE 2>/dev/null || echo "$FILE_SIZE")
echo -e "${BLUE}File size: $FILE_SIZE_HUMAN${NC}"

echo -e "${YELLOW}Downloading MBOX file from GCS...${NC}"
echo "This may take a while for large files..."

gsutil -o "GSUtil:parallel_process_count=1" -o "GSUtil:parallel_thread_count=1" cp "$GCS_URL" "$LOCAL_FILE"

if [ ! -f "$LOCAL_FILE" ]; then
    echo -e "${RED}Error: Failed to download file from GCS${NC}"
    exit 1
fi

echo -e "${GREEN}Download complete${NC}"

DOWNLOADED_SIZE=$(stat -f%z "$LOCAL_FILE" 2>/dev/null || stat -c%s "$LOCAL_FILE" 2>/dev/null)
if [ "$DOWNLOADED_SIZE" -ne "$FILE_SIZE" ]; then
    echo -e "${RED}Error: Downloaded file size mismatch${NC}"
    echo "Expected: $FILE_SIZE, Got: $DOWNLOADED_SIZE"
    rm -f "$LOCAL_FILE"
    exit 1
fi

echo -e "${GREEN}Download verified OK${NC}"

echo -e "${YELLOW}Copying MBOX file to mail directory...${NC}"
if [ ! -f "$USER_MANAGER" ]; then
    echo -e "${RED}Error: User manager script not found: $USER_MANAGER${NC}"
    rm -f "$LOCAL_FILE"
    exit 1
fi

"$USER_MANAGER" add "$USERNAME" "$PASSWORD" "$LOCAL_FILE"


echo -e "${GREEN}User setup complete${NC}"

# rm -f "$LOCAL_FILE"  # Keep backup file
echo -e "${GREEN}Cleanup complete${NC}"

echo ""
echo -e "${GREEN}=== Setup Complete ===${NC}"
