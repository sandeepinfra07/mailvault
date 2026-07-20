#!/bin/bash

# MBOX User Management Script
# Usage: mbox-user-manager.sh {add|remove|list|reset-password|status} [options]

DOVECOT_USERS="/etc/dovecot/users-local"
MAIL_BASE="/var/mail"
VMAIL_UID=5001
VMAIL_GID=5001
VMAIL_USER="vmail"
LOG_FILE="/var/log/mbox-manager.log"

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

# Logging function
log_action() {
    echo "$(date '+%Y-%m-%d %H:%M:%S') - $1" >> "$LOG_FILE"
}

# Validate input parameters
validate_username() {
    if [[ ! "$1" =~ ^[a-zA-Z0-9_.@-]+$ ]]; then
        echo -e "${RED}Error: Username must contain only letters, numbers, dots, hyphens, underscores, and @${NC}"
        exit 1
    fi
}

validate_password() {
    if [ ${#1} -lt 8 ]; then
        echo -e "${RED}Error: Password must be at least 8 characters long${NC}"
        exit 1
    fi
}

# Escape dots in username for use in grep/sed regex patterns
escape_for_regex() {
    echo "$1" | sed 's/\./\\./g'
}

# Function to add a new user
add_user() {
    local username=$1
    local password=$2
    local mbox_file=$3
    
    if [ -z "$username" ] || [ -z "$password" ] || [ -z "$mbox_file" ]; then
        echo -e "${RED}Error: Missing parameters${NC}"
        echo "Usage: $0 add <username> <password> <path_to_mbox_file>"
        exit 1
    fi
    
    validate_username "$username"
    validate_password "$password"
    
    # Check if user already exists
    if grep -F "${username}:" "$DOVECOT_USERS" 2>/dev/null; then
        echo -e "${YELLOW}User $username already exists — replacing${NC}"
        remove_user "$username" "silent"
    fi
    
    # Validate MBOX file
    if [ ! -f "$mbox_file" ]; then
        echo -e "${RED}Error: MBOX file $mbox_file not found${NC}"
        exit 1
    fi
    
    if [ ! -r "$mbox_file" ]; then
        echo -e "${RED}Error: MBOX file $mbox_file is not readable${NC}"
        exit 1
    fi
    
    echo -e "${GREEN}Adding MBOX user: $username${NC}"
    echo -e "${BLUE}MBOX file: $mbox_file${NC}"
    
    # Get file size
    local file_size=$(du -h "$mbox_file" | cut -f1)
    echo -e "${BLUE}File size: $file_size${NC}"
    
    # Create mail base directory if it doesn't exist
    if [ ! -d "$MAIL_BASE" ]; then
        mkdir -p "$MAIL_BASE"
        chown "$VMAIL_USER:$VMAIL_USER" "$MAIL_BASE"
        chmod 755 "$MAIL_BASE"
    fi
    
    # Copy MBOX file to standard location
    echo "Copying MBOX file..."
    local destination="$MAIL_BASE/$username"
    
    if command -v pv > /dev/null; then
        pv "$mbox_file" > "$destination"
    else
        cp "$mbox_file" "$destination" &
        local cp_pid=$!
        while kill -0 $cp_pid 2>/dev/null; do
            echo -n "."
            sleep 2
        done
        echo " Done"
        wait $cp_pid
    fi
    
    if [ ! -f "$destination" ]; then
        echo -e "${RED}Error: Failed to copy MBOX file${NC}"
        exit 1
    fi
    
    # Set correct permissions and ownership
    chown "$VMAIL_USER:$VMAIL_USER" "$destination"
    chmod 660 "$destination"
    
    # Create home directory structure
    mkdir -p "/home/vmail/$username/mail/indexes"
    chown -R "$VMAIL_USER:$VMAIL_USER" "/home/vmail/$username"
    chmod 755 "/home/vmail/$username"
    chmod 755 "/home/vmail/$username/mail"
    chmod 755 "/home/vmail/$username/mail/indexes"
    
    # Add user to Dovecot users file
    echo "${username}:${password}:${VMAIL_UID}:${VMAIL_GID}:${username}:/home/vmail/${username}::" >> "$DOVECOT_USERS"
    
    # Validate and restart Dovecot
    doveconf -n > /dev/null 2>&1
    if [ $? -ne 0 ]; then
        echo -e "${RED}Error: Dovecot configuration is invalid${NC}"
        sed -i "/^$(escape_for_regex "$username"):/d" "$DOVECOT_USERS"
        rm -f "$destination"
        exit 1
    fi
    
    systemctl restart dovecot
    
    if ! systemctl is-active --quiet dovecot; then
        echo -e "${RED}Error: Failed to restart Dovecot${NC}"
        sed -i "/^$(escape_for_regex "$username"):/d" "$DOVECOT_USERS"
        rm -f "$destination"
        exit 1
    fi
    
    log_action "MBOX user $username added (size: $file_size)"
    
    echo -e "${GREEN}✓ MBOX user $username added successfully${NC}"
    echo -e "  Username: $username"
    echo -e "  Password: [hidden]"
    echo -e "  MBOX size: $file_size"
    echo -e "  Location: $destination"
    echo ""
    echo -e "${YELLOW}Building index (this may take time for large files)...${NC}"
    /usr/local/bin/mbox-index.sh "$username" --retries 3 &
    echo -e "${GREEN}Index building started in background${NC}"
}

# Function to remove a user
remove_user() {
    local username=$1
    local silent=$2
    
    if [ -z "$username" ]; then
        echo -e "${RED}Error: Username required${NC}"
        echo "Usage: $0 remove <username>"
        exit 1
    fi
    
    validate_username "$username"
    
    if [ "$silent" != "silent" ]; then
        echo -e "${YELLOW}Removing MBOX user: $username${NC}"
    fi
    
    if ! grep -F "${username}:" "$DOVECOT_USERS" 2>/dev/null; then
        echo -e "${RED}Error: MBOX user $username not found${NC}"
        exit 1
    fi
    
    # Remove user's MBOX file
    if [ -f "$MAIL_BASE/$username" ]; then
        rm -f "$MAIL_BASE/$username"
    fi
    
    # Remove home directory
    if [ -d "/home/vmail/$username" ]; then
        rm -rf "/home/vmail/$username"
    fi
    
    # Remove from users file
    sed -i "/^$(escape_for_regex "$username"):/d" "$DOVECOT_USERS"
    
    # Restart Dovecot
    systemctl restart dovecot
    
    log_action "MBOX user $username removed"
    
    if [ "$silent" != "silent" ]; then
        echo -e "${GREEN}✓ MBOX user $username removed successfully${NC}"
    fi
}

# Function to list all users
list_users() {
    echo -e "${GREEN}MBOX Users${NC}"
    echo "========================================"
    
    if [ -f "$DOVECOT_USERS" ] && [ -s "$DOVECOT_USERS" ]; then
        printf "%-22s %-10s %-30s\n" "USERNAME" "MBOX" "INDEX STATUS"
        echo "------------------------------------------------------------------------------"
        
        while IFS=':' read -r username password uid gid gecos home shell; do
            local mbox_size="N/A"
            local location="$MAIL_BASE/$username"
            
            if [ -f "$location" ]; then
                mbox_size=$(du -h "$location" | cut -f1)
            fi
            
            if [ "$mbox_size" = "N/A" ]; then
                printf "%-22s %-10s %-30s\n" "$username" "$mbox_size" "NO MBOX FILE"
            else
                local index_status=$(/usr/local/bin/mbox-index.sh "$username" --status 2>/dev/null || echo "UNKNOWN")
                printf "%-22s %-10s %-30s\n" "$username" "$mbox_size" "$index_status"
            fi
        done < "$DOVECOT_USERS"
    else
        echo "No MBOX users configured"
    fi
}

# Function to reset password
reset_password() {
    local username=$1
    local new_password=$2
    
    if [ -z "$username" ] || [ -z "$new_password" ]; then
        echo -e "${RED}Error: Username and new password required${NC}"
        echo "Usage: $0 reset-password <username> <new_password>"
        exit 1
    fi
    
    validate_username "$username"
    validate_password "$new_password"
    
    if ! grep -F "${username}:" "$DOVECOT_USERS" 2>/dev/null; then
        echo -e "${RED}Error: MBOX user $username not found${NC}"
        exit 1
    fi
    
    # Update password
    escaped=$(escape_for_regex "$username")
    sed -i "s/^${escaped}:[^:]*:/${username}:${new_password}:/" "$DOVECOT_USERS"
    
    systemctl restart dovecot
    
    if systemctl is-active --quiet dovecot; then
        log_action "Password reset for MBOX user $username"
        echo -e "${GREEN}✓ Password updated for MBOX user $username${NC}"
    else
        echo -e "${RED}Error: Failed to restart Dovecot${NC}"
        exit 1
    fi
}


# Function to reindex a user
reindex_user() {
    local username=$1
    
    if [ -z "$username" ]; then
        echo -e "${RED}Error: Username required${NC}"
        echo "Usage: $0 reindex <username>"
        exit 1
    fi
    
    validate_username "$username"
    
    if ! grep -F "${username}:" "$DOVECOT_USERS" 2>/dev/null; then
        echo -e "${RED}Error: MBOX user $username not found${NC}"
        exit 1
    fi
    
    if [ ! -f "$MAIL_BASE/$username" ]; then
        echo -e "${RED}Error: MBOX file not found for $username${NC}"
        exit 1
    fi
    
    echo -e "${YELLOW}Re-indexing MBOX user: $username${NC}"
    echo -e "${BLUE}MBOX size: $(du -h "$MAIL_BASE/$username" | cut -f1)${NC}"
    
    /usr/local/bin/mbox-index.sh "$username" --retries 3 &
    echo -e "${GREEN}Index building started in background (PID $!)${NC}"
    
    log_action "Re-index started for MBOX user $username"
}

# Function to show status
show_status() {
    echo -e "${GREEN}MBOX System Status${NC}"
    echo "========================================"
    
    echo -e "\n${YELLOW}System Information:${NC}"
    echo "Hostname: $(hostname)"
    echo "IP Address: $(hostname -I | awk '{print $1}')"
    
    echo -e "\n${YELLOW}Service Status:${NC}"
    for service in apache2 mariadb dovecot; do
        if systemctl is-active --quiet $service; then
            echo -e "$service: ${GREEN}Running${NC}"
        else
            echo -e "$service: ${RED}Stopped${NC}"
        fi
    done
    
    echo -e "\n${YELLOW}Directory Status:${NC}"
    echo "Mail base directory: $MAIL_BASE"
    if [ -d "$MAIL_BASE" ]; then
        echo "  Owner: $(ls -ld $MAIL_BASE | awk '{print $3":"$4}')"
        echo "  Permissions: $(ls -ld $MAIL_BASE | awk '{print $1}')"
    else
        echo "  ${RED}Directory does not exist${NC}"
    fi
    
    echo -e "\n${YELLOW}MBOX Statistics:${NC}"
    if [ -f "$DOVECOT_USERS" ]; then
        local user_count=$(wc -l < "$DOVECOT_USERS" 2>/dev/null || echo "0")
        echo "Total MBOX users: $user_count"
        
        if [ "$user_count" -gt 0 ]; then
            local total_size=0
            while IFS=':' read -r username _; do
                if [ -f "$MAIL_BASE/$username" ]; then
                    local size=$(du -s "$MAIL_BASE/$username" 2>/dev/null | cut -f1 || echo "0")
                    total_size=$((total_size + size))
                fi
            done < "$DOVECOT_USERS"
            
            echo "Total MBOX size: $(numfmt --to=iec --from-unit=1024 $total_size 2>/dev/null || echo "Unknown")"
        fi
    else
        echo "Total MBOX users: 0"
    fi
    
    echo -e "\n${YELLOW}Active Indexing:${NC}"
    ps aux | grep "doveadm index" | grep -v grep || echo "  None"
    
    echo -e "\n${YELLOW}Web Access:${NC}"
    echo "  URL: http://$(hostname -I | awk '{print $1}')"
}

# Main script
case "$1" in
    add)
        add_user "$2" "$3" "$4"
        ;;
    remove)
        remove_user "$2"
        ;;
    list)
        list_users
        ;;
    reindex)
        reindex_user "$2"
        ;;
    reset-password)
        reset_password "$2" "$3"
        ;;
    status)
        show_status
        ;;
    *)
        echo -e "${YELLOW}MBOX User Management Script${NC}"
        echo "Usage: $0 {add|remove|list|reindex|reset-password|status} [options]"
        echo ""
        echo "Commands:"
        echo "  add <username> <password> <mbox_file>   - Add MBOX user"
        echo "  remove <username>                        - Remove MBOX user"
        echo "  list                                     - List users with index status"
        echo "  reindex <username>                         - Rebuild FTS index"
        echo "  reset-password <username> <password>    - Reset password"
        echo "  status                                   - Show system status"
        echo ""
        echo "Examples:"
        echo "  $0 add john secretpass123 /path/to/john.mbox"
        echo "  $0 remove john"
        echo "  $0 list"
        exit 1
        ;;
esac
