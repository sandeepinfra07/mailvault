# Mail Vault

GCS-based MBOX mail vault with Roundcube webmail and a Flask admin panel for user/indexing management.

## Directory Structure

```
mailvault/
├── admin-panel/                ← Flask admin panel
│   ├── app.py
│   ├── mbox-panel.service      ← systemd unit file
│   ├── requirements.txt
│   └── templates/
├── scripts/                    ← Management scripts
│   ├── mbox-index.sh           ← Indexing wrapper (retries, PID tracking, logging)
│   ├── mbox-setup-gcs.sh       ← GCS download + user creation
│   └── mbox-user-manager.sh    ← User CRUD, password reset, status
└── README.md
```

## Architecture

- **Web Server**: Apache 2.4 with Roundcube webmail
- **Database**: MariaDB for Roundcube sessions/settings
- **Mail Server**: Dovecot IMAP (passwd-file auth, mbox format)
- **FTS Indexing**: Xapian via `doveadm index`
- **Admin Panel**: Flask/gunicorn on port 5050, proxied via Apache
- **Storage**: Local HDD, MBOX files at `/var/mail/<user>`
- **GCS Integration**: gsutil for downloading MBOX from Google Cloud Storage

---

## System Requirements

- Ubuntu 22.04 (LXC container or bare metal)
- 8GB+ RAM (16GB+ recommended for large mailboxes)
- 100GB+ storage (HDD for MBOX, optional SSD for indexes)
- Root/sudo access
- Google Cloud SDK (`gsutil`) for GCS downloads

---

## Installation

### 1. System Preparation

```bash
sudo apt update && sudo apt upgrade -y
sudo apt install -y curl wget nano net-tools software-properties-common python3-pip

# Create mailvaultadmin user (runs the admin panel)
sudo useradd -m -s /bin/bash mailvaultadmin
sudo usermod -aG sudo mailvaultadmin
sudo usermod -aG docker mailvaultadmin  # optional, for container management

# Allow mailvaultadmin to run sudo without password (required for admin panel)
echo 'mailvaultadmin ALL=(ALL) NOPASSWD:ALL' | sudo tee /etc/sudoers.d/mailvaultadmin
sudo chmod 440 /etc/sudoers.d/mailvaultadmin

# Create vmail user (owns MBOX files and indexes)
sudo groupadd -g 5001 vmail
sudo useradd -g vmail -u 5001 vmail -d /home/vmail -s /usr/sbin/nologin
sudo mkdir -p /home/vmail /var/mail
sudo chown vmail:vmail /home/vmail /var/mail
```

### 2. Install Packages

```bash
sudo apt install -y apache2 mariadb-server \
  php php-mysql php-xml php-mbstring php-zip php-curl php-gd php-intl php-ldap php-imagick \
  dovecot-core dovecot-imapd dovecot-fts-xapian \
  unzip wget curl net-tools
```

> **Important**: `dovecot-fts-xapian` is required for full-text search indexing. Without it, the FTS plugin will not load and `doveadm index` will fail.

### 3. Configure MariaDB

```bash
sudo mysql_secure_installation
```

Create Roundcube database:

```sql
CREATE DATABASE roundcube DEFAULT CHARACTER SET utf8 COLLATE utf8_general_ci;
CREATE USER 'roundcube'@'localhost' IDENTIFIED BY '<your-password>';
GRANT ALL PRIVILEGES ON roundcube.* TO 'roundcube'@'localhost';
FLUSH PRIVILEGES;
```

### 4. Configure Dovecot

```bash
sudo cp -r /etc/dovecot /etc/dovecot.backup.$(date +%Y%m%d)
```

Replace `/etc/dovecot/dovecot.conf`:

```ini
# Dovecot configuration for Local MBOX files
protocols = imap
listen = *
base_dir = /var/run/dovecot/

# Logging
log_path = /var/log/dovecot.log
info_log_path = /var/log/dovecot-info.log
log_timestamp = "%Y-%m-%d %H:%M:%S "

# SSL settings (disabled for internal use)
ssl = no

# Authentication
disable_plaintext_auth = no
auth_mechanisms = plain login

# Mail location with separate index directory
mail_location = mbox:/home/vmail/%u/mail:INBOX=/var/mail/%u:INDEX=/home/vmail/%u/mail/indexes

mail_uid = vmail
mail_gid = vmail
first_valid_uid = 5001
last_valid_uid = 5001

# Allow reading MBOX files
mail_access_groups = vmail

# Enable FTS plugins globally (also needed for doveadm CLI)
mail_plugins = fts fts_xapian

# Disable mmap to avoid "Cannot allocate memory" with large index caches
mmap_disable = yes

# Performance settings for large MBOX files
mbox_read_locks = fcntl
mbox_write_locks = fcntl
mbox_lazy_writes = yes
mbox_very_dirty_syncs = yes
mbox_min_index_size = 128k
lock_method = fcntl
mbox_lock_timeout = 300s

# Namespace configuration
namespace inbox {
  inbox = yes
  prefix = 
  separator = /
  
  mailbox Drafts {
    auto = create
    special_use = \Drafts
  }
  mailbox Sent {
    auto = create
    special_use = \Sent
  }
  mailbox Trash {
    auto = create
    special_use = \Trash
  }
  mailbox Spam {
    auto = create
    special_use = \Junk
  }
}

# Authentication configuration
passdb {
  driver = passwd-file
  args = scheme=PLAIN username_format=%u /etc/dovecot/users-local
}

userdb {
  driver = passwd-file
  args = username_format=%u /etc/dovecot/users-local
  default_fields = uid=vmail gid=vmail home=/home/vmail/%u
}

# Service configurations
service imap-login {
  inet_listener imap {
    port = 143
  }
  process_min_avail = 1
  service_count = 0
  process_limit = 100
}

# POP3 disabled for archive vault

service auth {
  unix_listener auth-userdb {
    mode = 0660
    user = vmail
    group = vmail
  }
}

service imap {
  process_limit = 100
  process_min_avail = 1
  vsz_limit = 1G
}

# Reduce stats overhead
service stats {
  unix_listener stats-reader {
    mode = 0660
  }
  unix_listener stats-writer {
    mode = 0660
  }
}

# Plugin settings
plugin {
  fts = xapian
  fts_xapian = partial=3 full=20
  fts_autoindex = yes
  fts_enforced = no
  fts_autoindex_exclude = \Trash
}

# Increase memory limit for indexer-worker for large mailboxes
service indexer-worker {
  vsz_limit = 2G
  process_limit = 1
}

# Protocol settings
protocol imap {
  mail_max_userip_connections = 20
  mail_plugins = fts fts_xapian
}
```

Create users file:

```bash
sudo touch /etc/dovecot/users-local
sudo chmod 640 /etc/dovecot/users-local
sudo chown root:dovecot /etc/dovecot/users-local
```

### 5. Install and Configure Roundcube

```bash
cd /tmp
wget https://github.com/roundcube/roundcubemail/releases/download/1.6.5/roundcubemail-1.6.5-complete.tar.gz
tar -xzf roundcubemail-1.6.5-complete.tar.gz
mv roundcubemail-1.6.5 /var/www/html/roundcube
rm roundcubemail-1.6.5-complete.tar.gz

sudo chown -R www-data:www-data /var/www/html/roundcube
sudo find /var/www/html/roundcube -type f -exec chmod 644 {} \;
sudo find /var/www/html/roundcube -type d -exec chmod 755 {} \;
sudo chmod -R 755 /var/www/html/roundcube/temp
sudo chmod -R 755 /var/www/html/roundcube/logs

sudo mysql -u roundcube -p roundcube < /var/www/html/roundcube/SQL/mysql.initial.sql
```

Configure `/var/www/html/roundcube/config/config.inc.php` (replace passwords):

```php
<?php
$config['db_dsnw'] = 'mysql://roundcube:<password>@localhost/roundcube';
$config['default_host'] = 'localhost';
$config['default_port'] = 143;
$config['imap_auth_type'] = null;
$config['imap_timeout'] = 600;
$config['des_key'] = '<generate-with-openssl-rand-base64-24>';
$config['product_name'] = 'Mail Vault';
$config['force_https'] = false;
$config['login_autocomplete'] = 2;
$config['session_lifetime'] = 30;
$config['skin'] = 'elastic';
$config['language'] = 'en_US';
$config['mail_pagesize'] = 50;
$config['prefer_html'] = true;
$config['preview_pane'] = true;
$config['enable_caching'] = true;
$config['message_cache_lifetime'] = '10d';
$config['enable_installer'] = false;
$config['plugins'] = array();
$config['max_message_size'] = '200M';
$config['imap_cache'] = 'db';
$config['messages_cache'] = true;
?>
```

### 6. Configure Apache

```bash
sudo a2enmod rewrite ssl headers proxy proxy_http
```

Create `/etc/apache2/sites-available/roundcube.conf` (replace `ServerName` with your IP/domain):

```apache
<VirtualHost *:80>
    ServerName <your-server-ip>
    ServerAlias <your-domain>
    RewriteEngine On
    RewriteRule ^/admin$ /admin/ [R=301,L]
    RewriteRule ^/log/(.*)$ /admin/log/$1 [R=301,L]
    RewriteRule ^/users$ /admin/users [R=301,L]
    RewriteRule ^/logs$ /admin/logs [R=301,L]
    RewriteRule ^/login$ /admin/login [R=301,L]
    RewriteRule ^/logout$ /admin/logout [R=301,L]
    DocumentRoot /var/www/html/roundcube

    <IfModule mod_proxy.c>
        ProxyPass /admin/ http://127.0.0.1:5050/
        ProxyPassReverse /admin/ http://127.0.0.1:5050/
        RequestHeader set X-Script-Name "/admin"
    </IfModule>

    <Directory /var/www/html/roundcube>
        Options -Indexes +FollowSymLinks
        AllowOverride All
        Require all granted
        DirectoryIndex index.php index.html
    </Directory>

    <Directory /var/www/html/roundcube/config>
        Require all denied
    </Directory>

    <Directory /var/www/html/roundcube/temp>
        Require all denied
    </Directory>

    <Directory /var/www/html/roundcube/logs>
        Require all denied
    </Directory>

    php_value memory_limit 2048M
    php_value max_execution_time 600
    php_value post_max_size 200M
    php_value upload_max_filesize 200M

    ErrorLog ${APACHE_LOG_DIR}/error.log
    CustomLog ${APACHE_LOG_DIR}/access.log combined
</VirtualHost>
```

```bash
sudo a2dissite 000-default.conf
sudo a2ensite roundcube.conf
sudo apache2ctl configtest
sudo systemctl restart apache2
```

### 7. Install Google Cloud SDK (gsutil)

```bash
# Download and install Google Cloud SDK as mailvaultadmin user
sudo -u mailvaultadmin bash -c '
cd /tmp
curl -O https://dl.google.com/dl/cloudsdk/channels/rapid/downloads/google-cloud-cli-linux-x86_64.tar.gz
tar -xf google-cloud-cli-linux-x86_64.tar.gz
./google-cloud-sdk/install.sh --quiet --path-update true
'

# Authenticate (run as mailvaultadmin)
sudo -u mailvaultadmin /home/mailvaultadmin/google-cloud-sdk/bin/gcloud auth login
# OR for service accounts:
# sudo -u mailvaultadmin /home/mailvaultadmin/google-cloud-sdk/bin/gcloud auth activate-service-account --key-file=/path/to/key.json

# Verify gsutil works (run as mailvaultadmin)
sudo -u mailvaultadmin /home/mailvaultadmin/google-cloud-sdk/bin/gsutil ls gs://
```

### 8. Install Management Scripts

```bash
sudo cp scripts/mbox-user-manager.sh /usr/local/bin/mbox-user-manager.sh
sudo cp scripts/mbox-setup-gcs.sh /usr/local/bin/mbox-setup-gcs.sh
sudo cp scripts/mbox-index.sh /usr/local/bin/mbox-index.sh
sudo chmod +x /usr/local/bin/mbox-*.sh
```

### 9. Install Admin Panel

```bash
sudo mkdir -p /opt/admin-panel
sudo cp admin-panel/* /opt/admin-panel/
cd /opt/admin-panel
pip install -r requirements.txt
```

Create the environment file and systemd service:

```bash
# Create secrets file (restricted permissions)
sudo tee /etc/mbox-panel.env > /dev/null << EOF
ADMIN_PASSWORD=<admin-password>
VIEWER_PASSWORD=<viewer-password>
ROUNDCUBE_DB_PASS=<roundcube-db-password>
SECRET_KEY=$(openssl rand -hex 24)
EOF
sudo chown mailvaultadmin:mailvaultadmin /etc/mbox-panel.env
sudo chmod 600 /etc/mbox-panel.env
```

```bash
sudo cp admin-panel/mbox-panel.service /etc/systemd/system/mbox-panel.service
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable mbox-panel
sudo systemctl start mbox-panel
```

### 10. Start Services

```bash
sudo systemctl restart mariadb dovecot apache2 mbox-panel
```

### 11. Verify Installation

```bash
# Check all services
sudo systemctl status apache2 mariadb dovecot mbox-panel

# Test admin panel
curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:5050/
# Should return 302 (redirect to login)

# Test Dovecot
nc -z localhost 143 && echo "IMAP OK"

# Test gsutil
gsutil ls gs://
```

---

## Environment Variables

| Variable | Description | Location |
|----------|-------------|----------|
| `ADMIN_PASSWORD` | Admin login password | `/etc/mbox-panel.env` |
| `VIEWER_PASSWORD` | View-only login (empty = disabled) | `/etc/mbox-panel.env` |
| `SECRET_KEY` | Flask session key | `/etc/mbox-panel.env` |
| `ROUNDCUBE_DB_PASS` | Roundcube MySQL password | `/etc/mbox-panel.env` |

---

## Scripts

### mbox-user-manager.sh

```bash
mbox-user-manager.sh add <username> <password> <mbox_file>
mbox-user-manager.sh remove <username>
mbox-user-manager.sh list
mbox-user-manager.sh reset-password <username> <new_password>
mbox-user-manager.sh reindex <username>
mbox-user-manager.sh status
```

### mbox-setup-gcs.sh

Downloads an MBOX from GCS and creates the user:

```bash
mbox-setup-gcs.sh gs://bucket/path/file.mbox <username> <password>
```

### mbox-index.sh

Indexing wrapper with retries, PID tracking, and logging:

```bash
mbox-index.sh <username>              # Start indexing (3 retries)
mbox-index.sh <username> --status     # Check index status
```

---

## Adding Users

### Via Admin Panel (recommended)

1. Open `http://<server>/admin/`
2. Login with admin password
3. Go to **Add User**
4. Enter GCS URL, username, and password
5. Progress is tracked live on the Users page

### Via CLI

```bash
# From GCS
sudo mbox-setup-gcs.sh gs://bucket/user.mbox username password

# From local file
sudo mbox-user-manager.sh add username password /path/to/file.mbox
```

---

## Backup & Restore

### What to Back Up

| Data | Path | Size | Criticality |
|------|------|------|-------------|
| User accounts | `/etc/dovecot/users-local` | ~8KB | CRITICAL (passwords + metadata) |
| MBOX files | `/var/mail/*.mbox` | ~3.6TB | CRITICAL (email data) |
| Env secrets | `/etc/mbox-panel.env` | 4 lines | CRITICAL (passwords) |
| Dovecot config | `/etc/dovecot/dovecot.conf` | ~3KB | HIGH |
| Apache config | `/etc/apache2/sites-available/roundcube.conf` | ~1KB | HIGH |
| Admin panel | `/opt/admin-panel/` | ~50KB | HIGH (code in repo) |
| Xapian indexes | `/home/vmail/` | ~36GB | MEDIUM (rebuildable) |
| Roundcube DB | MariaDB `roundcube` database | ~1MB | LOW (rebuildable) |

### Backup Commands

```bash
# Users file (most critical - has all credentials)
sudo cp /etc/dovecot/users-local /backup/users-local.$(date +%Y%m%d)

# Configs
sudo cp /etc/dovecot/dovecot.conf /backup/dovecot.conf.$(date +%Y%m%d)
sudo cp /etc/apache2/sites-available/roundcube.conf /backup/roundcube.conf.$(date +%Y%m%d)
sudo cp /etc/mbox-panel.env /backup/mbox-panel.env.$(date +%Y%m%d)

# MBOX files (large - use rsync or tar)
sudo rsync -avP /var/mail/ /backup/mbox-files/

# Roundcube database
mysqldump -u roundcube -p roundcube > /backup/roundcube-db.$(date +%Y%m%d).sql
```

### Restore Procedure

If rebuilding from scratch:

1. Follow Installation steps 1-10 above
2. Restore `/etc/dovecot/users-local` from backup
3. Restore MBOX files to `/var/mail/`
4. Restore `/etc/mbox-panel.env` from backup
5. Restore Dovecot and Apache configs from backup
6. Run `sudo systemctl restart dovecot apache2 mbox-panel`
7. Re-index all users: `mbox-index.sh <username>` for each user

> **Note**: Xapian indexes (`/home/vmail/`) are not backed up. They will be rebuilt automatically when users log in, or manually via `mbox-index.sh <username>`.

---

## Key Paths

| Path | Description |
|------|-------------|
| `/var/mail/<user>` | MBOX file |
| `/home/vmail/<user>/` | Dovecot home + Xapian index |
| `/etc/dovecot/users-local` | Dovecot passwd-file (root:dovecot 640) |
| `/etc/dovecot/dovecot.conf` | Dovecot main config |
| `/etc/mbox-panel.env` | Admin panel secrets (chmod 600) |
| `/etc/sudoers.d/mailvaultadmin` | Passwordless sudo for mailvaultadmin |
| `/opt/admin-panel/` | Flask admin panel |
| `/usr/local/bin/mbox-*.sh` | Management scripts |
| `/var/log/mbox-index-<user>.log` | Per-user indexing logs |
| `/var/log/dovecot.log` | Dovecot log |

---

## Maintenance

```bash
# System status
mbox-user-manager.sh status

# List users
mbox-user-manager.sh list

# Check indexing progress
ps aux | grep "doveadm index"
du -sh /home/vmail/*/mail/indexes

# Restart services
sudo systemctl restart dovecot apache2 mbox-panel

# View admin panel logs
tail -f /var/log/mbox-panel-error.log
```

---

## Troubleshooting

**Services not starting:**
```bash
sudo systemctl status apache2 dovecot mariadb mbox-panel
sudo journalctl -xeu dovecot
```

**User can't login:**
```bash
sudo grep username /etc/dovecot/users-local
sudo ls -lh /var/mail/username
sudo tail -50 /var/log/dovecot.log
```

**Slow email loading (indexing):**
```bash
ps aux | grep "doveadm index"
mbox-index.sh username --status
```

**Admin panel shows 0 users:**
```bash
# Check sudo works for mailvaultadmin
sudo -u mailvaultadmin sudo cat /etc/dovecot/users-local | head -1

# Check mbox-panel.service has NoNewPrivileges removed
grep NoNewPrivileges /etc/systemd/system/mbox-panel.service

# Check env vars loaded
sudo cat /proc/$(systemctl show -p MainPID mbox-panel --value)/environ | tr '\0' '\n' | grep ADMIN
```

**Admin panel not accessible:**
```bash
sudo systemctl status mbox-panel
curl -s http://127.0.0.1:5050/ | head -5
sudo tail -20 /var/log/mbox-panel-error.log
```

**FTS indexing fails:**
```bash
# Verify dovecot-fts-xapian is installed
dpkg -l | grep dovecot-fts-xapian

# Verify FTS plugin loads
doveconf -n | grep fts

# Check indexer-worker memory limit
doveconf service indexer-worker/vsz_limit
```
