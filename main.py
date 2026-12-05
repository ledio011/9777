import hashlib
import hmac
import json
import os
import random
import secrets
import shutil
import socket
import struct
import threading
import time
import traceback

PORT = int(os.environ.get("PORT", 9777))
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH")
if not DATA_DIR or not os.path.isdir(DATA_DIR):
    raise RuntimeError("Railway persistent volume is not mounted; refusing to use ephemeral login storage")
DB_FILE = os.path.join(DATA_DIR, "accounts.json")
BAK_DB_FILE = DB_FILE + ".bak"
TMP_DB_FILE = DB_FILE + ".tmp"
PRE_ENROLLMENT_FILE = os.path.join(DATA_DIR, "accounts.before-70-enrollment.json")
ENROLLMENT_MARKER = os.path.join(DATA_DIR, ".atg_70_account_enrollment_v1")
ACCOUNTS_LOCK = threading.RLock()

GAME_HOST = os.environ.get("GAME_HOST", "yamanote.proxy.rlwy.net").strip()
GAME_PORT = int(os.environ.get("GAME_PORT", "15589"))

# Set to True only when you need the detailed packet logs for debugging.
DEBUG = False


def log(*args):
    if DEBUG:
        print(*args)


# APK Source of Truth: GameSettingData.GameVersion = "1.012.017"
# APK Source of Truth: DataVersion = "200"
GAME_VERSION = "1.012.017"
DATA_VERSION = "205"

BAK_DB_FILE = DB_FILE + ".bak"
TMP_DB_FILE = DB_FILE + ".tmp"

# Asset folder: next to this script, falling back to ./assets (original behaviour).
_script_assets = os.path.join(SCRIPT_DIR, "assets")
ASSET_DIR = os.path.realpath(
    _script_assets if os.path.isdir(_script_assets) else os.path.join(os.getcwd(), "assets")
)


# ---------------------------------------------------------------------------
# Resource version + per-account download decision (asked from the 9555 game
# server, which owns the character database and serves the GitHub RES files).
#   new account (no character has claimed the download reward yet)
#       -> downloadFlag 0: enter the game, download from the city tip on 9555
#          (that character gets the download reward)
#   existing account (a character already claimed the download reward)
#       -> downloadFlag 1: download the latest files right here at login
#          (any NEW character on that account still sees the city tip, shows
#           "Complete" and claims its own reward)
# If 9555 cannot be reached, fall back to the old behaviour (flag 0).
# ---------------------------------------------------------------------------
import urllib.error
import urllib.parse
import urllib.request

RESOURCE_SERVER_URL = os.environ.get(
    "RESOURCE_SERVER_URL", "https://9555-1-production.up.railway.app").strip().rstrip("/")
ACCOUNT_STATUS_TOKEN = os.environ.get("ACCOUNT_STATUS_TOKEN", "").strip()
# Owner-only readable-password lookup. The GET /owner/passwords endpoint is
# DISABLED unless this secret is set (in Railway Variables, never in the file or
# on GitHub). It only lets the owner read back the account keys the game itself
# generates; it never changes any password or how players log in.
OWNER_PASSWORD_TOKEN = os.environ.get("OWNER_PASSWORD_TOKEN", "").strip()
_VERSION_CACHE = {"value": None, "time": 0.0}
_VERSION_CACHE_LOCK = threading.Lock()
_VERSION_CACHE_SECONDS = 30


def _http_get(path, headers=None, timeout=4):
    request = urllib.request.Request(RESOURCE_SERVER_URL + path, headers=headers or {})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read(4096).decode("utf-8", "replace").strip()


def current_data_version():
    """The resource version 9555 serves right now (cached briefly)."""
    with _VERSION_CACHE_LOCK:
        if (_VERSION_CACHE["value"] is not None
                and time.time() - _VERSION_CACHE["time"] < _VERSION_CACHE_SECONDS):
            return _VERSION_CACHE["value"]
    try:
        value = _http_get("/ATG_VERSION")
        if value.isdigit():
            with _VERSION_CACHE_LOCK:
                _VERSION_CACHE["value"] = value
                _VERSION_CACHE["time"] = time.time()
            return value
    except Exception as exc:
        print("[VERSION] could not read version from 9555:", repr(exc))
    with _VERSION_CACHE_LOCK:
        return _VERSION_CACHE["value"] or DATA_VERSION


def account_download_status(account_id):
    """Return (download_flag, data_version) for this login account."""
    version = current_data_version()
    # ACCOUNT_STATUS_TOKEN is optional: sent when set (must then match the 9555
    # service variable), otherwise the open lookup on 9555 is used.
    headers = {"X-ATG-Token": ACCOUNT_STATUS_TOKEN} if ACCOUNT_STATUS_TOKEN else {}
    try:
        raw = _http_get("/ATG_ACCOUNT_STATUS/" + urllib.request.quote(account_id, safe=""),
                        headers=headers)
        status = json.loads(raw)
        if str(status.get("version", "")).isdigit():
            version = str(status["version"])
        flag = 1 if status.get("rewarded") else 0
        print(f"[VERIFY] account={account_id} download decision: flag={flag} version={version}"
              f" ({'download at login' if flag else 'in-game city download tip'})")
        return flag, version
    except Exception as exc:
        print("[VERIFY] account status unavailable, using city download (flag 0):", repr(exc))
        return 0, version



def _write_accounts_file(accs, keep_backup=True):
    """Write the login database atomically; return False if persistence fails."""
    if not isinstance(accs, dict):
        return False
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(TMP_DB_FILE, "w", encoding="utf-8") as f:
            json.dump(accs, f, indent=4)
            f.flush()
            os.fsync(f.fileno())

        if keep_backup and os.path.exists(DB_FILE):
            shutil.copy2(DB_FILE, BAK_DB_FILE)

        os.replace(TMP_DB_FILE, DB_FILE)
        try:
            dir_fd = os.open(DATA_DIR, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except Exception:
            pass
        return True
    except Exception as exc:
        print("[ACCOUNTS] database save failed:", repr(exc))
        try:
            if os.path.exists(TMP_DB_FILE):
                os.remove(TMP_DB_FILE)
        except Exception:
            pass
        return False


def save_accounts(accs):
    """Serialized atomic database writer."""
    with ACCOUNTS_LOCK:
        return _write_accounts_file(accs, keep_backup=True)


def load_accounts():
    """Load every saved account without a hard-coded account allowlist."""
    os.makedirs(DATA_DIR, exist_ok=True)
    legacy_main = os.path.join(SCRIPT_DIR, "accounts.json")
    legacy_backup = legacy_main + ".bak"

    # Preserve the old files once before changing the account-store behavior.
    if not os.path.exists(ENROLLMENT_MARKER):
        sources = [
            (DB_FILE, PRE_ENROLLMENT_FILE),
            (BAK_DB_FILE, PRE_ENROLLMENT_FILE + ".bak"),
            (legacy_main, PRE_ENROLLMENT_FILE + ".legacy"),
            (legacy_backup, PRE_ENROLLMENT_FILE + ".legacy.bak"),
        ]
        for source, destination in sources:
            try:
                if (os.path.isfile(source)
                        and os.path.abspath(source) != os.path.abspath(destination)
                        and not os.path.exists(destination)):
                    shutil.copy2(source, destination)
            except Exception as exc:
                print("[ACCOUNTS] pre-enrollment backup warning:", repr(exc))

    # Prefer the persistent primary database, then its backup, then legacy
    # deployment-directory files. Merge missing accounts without overwriting
    # a populated persistent credential with an older legacy value.
    loaded_accounts = {}
    primary_data = None
    valid_database_found = False
    candidates = (DB_FILE, BAK_DB_FILE, legacy_main, legacy_backup)

    for candidate in candidates:
        try:
            with open(candidate, "r", encoding="utf-8") as account_file:
                data = json.load(account_file)
            if not isinstance(data, dict):
                continue

            valid_database_found = True
            if candidate == DB_FILE:
                primary_data = data

            for account_id, credential in data.items():
                if not isinstance(account_id, str) or not account_id:
                    continue
                previous = loaded_accounts.get(account_id)
                if (account_id not in loaded_accounts
                        or previous in (None, "") and credential not in (None, "")):
                    loaded_accounts[account_id] = credential
        except FileNotFoundError:
            continue
        except Exception as exc:
            print("[ACCOUNTS] database read/recovery warning:", candidate, repr(exc))

    if not valid_database_found:
        if os.path.exists(ENROLLMENT_MARKER):
            raise RuntimeError(
                "Login database and backup are unavailable; refusing to reset existing account credentials"
            )
        loaded_accounts = {}

    # Keep the persistent primary file synchronized with recovered/merged data.
    # Do not overwrite the existing backup during this startup recovery.
    if primary_data != loaded_accounts:
        if not _write_accounts_file(loaded_accounts, keep_backup=False):
            raise RuntimeError("Could not restore the persistent account login database")

    if not os.path.exists(ENROLLMENT_MARKER):
        marker_tmp = ENROLLMENT_MARKER + ".tmp"
        with open(marker_tmp, "w", encoding="utf-8") as marker_file:
            marker_file.write("account database initialized without an account allowlist\n")
            marker_file.flush()
            os.fsync(marker_file.fileno())
        os.replace(marker_tmp, ENROLLMENT_MARKER)
        print("[ACCOUNTS] initialized unrestricted account database:", len(loaded_accounts))

    return loaded_accounts


def _hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("ascii"), salt, 240000)
    return {"scheme": "pbkdf2_sha256", "salt": salt.hex(), "hash": digest.hex()}


def _password_matches(stored, candidate):
    if isinstance(stored, dict) and stored.get("scheme") == "pbkdf2_sha256":
        try:
            salt = bytes.fromhex(stored["salt"])
            expected = bytes.fromhex(stored["hash"])
            actual = hashlib.pbkdf2_hmac("sha256", candidate.encode("ascii"), salt, 240000)
            return hmac.compare_digest(actual, expected)
        except Exception:
            return False
    if isinstance(stored, str):
        return hmac.compare_digest(stored, candidate)
    return False


def _valid_new_password(value):
    return (
        isinstance(value, str)
        and len(value) == 12
        and all("0" <= char <= "9" for char in value)
    )


def _with_plain(credential, password):
    """Return a credential that records the readable password for the owner while
    keeping the login verifier (hash/salt) byte-for-byte unchanged.

    Adds a "plain" field beside an existing pbkdf2 credential. Returns the same
    object unchanged when nothing needs writing (so logins don't trigger a disk
    write every time). Never weakens or rewrites the hash used to check logins.
    """
    if isinstance(credential, dict):
        if credential.get("plain") == password:
            return credential
        updated = dict(credential)
        updated["plain"] = password
        return updated
    # A legacy bare-string credential is already the readable password: leave it.
    return credential


def _readable_password(credential):
    """The readable password for a stored credential, or None if not captured."""
    if isinstance(credential, dict):
        return credential.get("plain")
    if isinstance(credential, str):
        return credential
    return None


accounts = load_accounts()

def encode_sproto(fields, fn=None):
    if not fields:
        return struct.pack("<H", 0)

    fields = sorted(fields, key=lambda item: item[0])
    header = []
    body = bytearray()
    last_tag = -1

    for tag, value in fields:
        skip = tag - last_tag - 1
        if skip > 0:
            header.append(2 * (skip - 1) + 1)

        if value is None:
            header.append(1)
        elif isinstance(value, bool):
            header.append((1 if value else 0) * 2 + 2)
        elif isinstance(value, int):
            if 0 <= value <= 32766:
                header.append((value + 1) * 2)
            else:
                header.append(0)
                if -2147483648 <= value <= 2147483647:
                    body += struct.pack("<I", 4) + struct.pack("<i", value)
                else:
                    body += struct.pack("<I", 8) + struct.pack("<q", value)
        elif isinstance(value, str):
            header.append(0)
            payload = value.encode("utf-8")
            body += struct.pack("<I", len(payload)) + payload
        elif isinstance(value, (bytes, bytearray)):
            header.append(0)
            payload = bytes(value)
            body += struct.pack("<I", len(payload)) + payload
        elif isinstance(value, list):
            header.append(0)
            payload = b"".join(value)
            body += struct.pack("<I", len(payload)) + payload
        else:
            header.append(0)
            payload = str(value).encode("utf-8")
            body += struct.pack("<I", len(payload)) + payload

        last_tag = tag

    res = struct.pack("<H", len(header))
    for item in header:
        res += struct.pack("<H", item)
    return res + body


def decode_sproto(data, offset=0):
    if len(data) < offset + 2:
        return {}

    fn = struct.unpack("<H", data[offset:offset + 2])[0]
    h_ptr, b_ptr = offset + 2, offset + 2 + fn * 2
    fields, curr_tag = {}, -1
    for i in range(fn):
        v = struct.unpack("<H", data[h_ptr + i * 2: h_ptr + i * 2 + 2])[0]
        if v == 0:
            curr_tag += 1
            if b_ptr + 4 <= len(data):
                l = struct.unpack("<I", data[b_ptr:b_ptr + 4])[0]
                fields[curr_tag] = data[b_ptr + 4:b_ptr + 4 + l]
                b_ptr += 4 + l
        elif v == 1:
            curr_tag += 1
        elif v & 1:
            curr_tag += (v >> 1) + 1
        else:
            curr_tag += 1
            fields[curr_tag] = (v >> 1) - 1
    return fields


def sproto_pack(data):
    out = bytearray()
    for i in range(0, len(data), 8):
        chunk = data[i:i + 8]
        if len(chunk) < 8:
            chunk += b"\x00" * (8 - len(chunk))
        mask = 0
        for j in range(8):
            if chunk[j] != 0:
                mask |= (1 << j)
        if mask == 0xFF:
            out.append(0xFF)
            out.append(0)
            out.extend(chunk)
        else:
            out.append(mask)
            for j in range(8):
                if mask & (1 << j):
                    out.append(chunk[j])
    return bytes(out)


def sproto_unpack(data):
    out = bytearray()
    i = 0
    n = len(data)
    while i < n:
        mask = data[i]
        i += 1
        if mask == 0xFF:
            if i >= n:
                break
            count = (data[i] + 1) * 8
            i += 1
            out.extend(data[i:i + count])
            i += count
        else:
            for bit in range(8):
                if mask & (1 << bit):
                    if i < n:
                        out.append(data[i])
                        i += 1
                else:
                    out.append(0)
    return bytes(out)


def build_game_server(server_id, name, host, port, area, timezone):
    # Matches SprotoType.game_server (Tags 0-10) and ServerData table
    return encode_sproto([
        (0, server_id),   # serverId
        (1, name),        # serverName
        (2, host),        # serverIP
        (3, port),        # serverPort
        (4, 1),           # serverState: 1=Normal (Yellow in GameDefine.cs)
        (5, -4),          # serverPlayerState: -4=Normal load
        (6, area),        # serverArea: 1=Europe, 0=America, 2=Asia
        (7, 1),           # serverRank
        (8, timezone),    # serverTimeZone
        (9, 1),           # serverWeight
        (10, 0),          # newServer: 0=Old
    ])


def build_visitor_response(uid, key, state=0):
    return encode_sproto([(0, uid), (1, key), (2, state)])


def build_verify_response(session, game_servers, state=0, download_flag=0, data_version=None):
    return encode_sproto([
        (0, state),
        (1, session),
        (2, [struct.pack("<I", len(s)) + s for s in game_servers]),
        (3, "302#303"), # Recommended Europe servers
        (5, GAME_VERSION), # versionCode: must match APK's GameVersion
        (6, data_version or current_data_version()),   # dataVersionCode: live 9555 version
        # downloadFlag 0 = new account: download later from the city tip on 9555
        #                  (DownloadTipRootLogic.Reset() switches the flag to 1 there).
        # downloadFlag 1 = account already claimed the download reward: the APK
        #                  downloads the latest files during this login.
        (7, 1 if download_flag else 0),
        (8,
            "Welcome to Auto Theft Revival!\n"
            "I am working so hard to bring the OG game back as it was before.\n"
            "Currently, there are lots of bugs. To report bugs, please join our WhatsApp group below!\n"
            "https://chat.whatsapp.com/FdTIW31DQjA0QvifT4r89x"
        ),
        (9, "1"),
    ])


def build_update_game_server_response(game_servers):
    return encode_sproto([(2, [struct.pack("<I", len(s)) + s for s in game_servers])])


def handle_message(msg, session, body=None):
    if msg == 2:
        # Register a new account and persist its credential before returning it.
        with ACCOUNTS_LOCK:
            account_id = None
            for _ in range(100):
                candidate = "68" + "".join(
                    secrets.choice("0123456789") for _ in range(12)
                )
                if candidate not in accounts:
                    account_id = candidate
                    break

            if account_id is None:
                log("[REGISTER] could not generate a unique account ID")
                return build_visitor_response("", "", 1)

            account_key = "".join(
                secrets.choice("0123456789") for _ in range(12)
            )
            new_credential = _hash_password(account_key)
            new_credential["plain"] = account_key  # readable copy for the owner
            updated_accounts = dict(accounts)
            updated_accounts[account_id] = new_credential

            if not save_accounts(updated_accounts):
                log("[REGISTER] rejected: account database save failed")
                return build_visitor_response("", "", 1)

            accounts.clear()
            accounts.update(updated_accounts)

        log("[REGISTER] created and saved a new account")
        return build_visitor_response(account_id, account_key, 0)

    if msg == 3:
        body = body or {}
        account_id = body.get(0, b"")
        account_key = body.get(1, b"")
        if isinstance(account_id, (bytes, bytearray)):
            account_id = account_id.decode("utf-8", errors="replace")
        if isinstance(account_key, (bytes, bytearray)):
            account_key = account_key.decode("utf-8", errors="replace")

        if (not isinstance(account_id, str) or not account_id
                or not _valid_new_password(account_key)):
            log("[VERIFY] rejected invalid credentials")
            return encode_sproto([(0, 1)])

        with ACCOUNTS_LOCK:
            if account_id not in accounts:
                log("[VERIFY] rejected unknown account ID")
                return encode_sproto([(0, 1)])

            stored_password = accounts.get(account_id)
            if stored_password is None or stored_password == "":
                # Existing IDs imported from the game database can enroll
                # their first password once. New IDs are created by msg == 2.
                new_credential = _hash_password(account_key)
                new_credential["plain"] = account_key  # readable copy for the owner
                updated_accounts = dict(accounts)
                updated_accounts[account_id] = new_credential
                if not save_accounts(updated_accounts):
                    log("[VERIFY] password enrollment failed: database save failed")
                    return encode_sproto([(0, 1)])
                accounts.clear()
                accounts.update(updated_accounts)
                log("[VERIFY] first password enrolled for an existing account")
            elif not _password_matches(stored_password, account_key):
                log("[VERIFY] rejected incorrect password")
                return encode_sproto([(0, 1)])
            else:
                # Correct password. Make sure the owner-readable copy is on file.
                # This never changes the hash and must never block a valid login,
                # so a failed save here is ignored and the player still gets in.
                updated_credential = _with_plain(stored_password, account_key)
                if updated_credential is not stored_password:
                    updated_accounts = dict(accounts)
                    updated_accounts[account_id] = updated_credential
                    if save_accounts(updated_accounts):
                        accounts.clear()
                        accounts.update(updated_accounts)
                    else:
                        log("[VERIFY] readable-copy save failed; login still allowed")

        # Data from ServerData table
        servers = [
            # Europe (Area 1)
            build_game_server(302, "EU-001(UTC+1)", GAME_HOST, GAME_PORT, 1, 1),
            build_game_server(303, "EU-002(UTC+1)", GAME_HOST, GAME_PORT, 1, 1),
            build_game_server(304, "EU-003(UTC+1)", GAME_HOST, GAME_PORT, 1, 1),
            build_game_server(305, "EU-004(UTC+1)", GAME_HOST, GAME_PORT, 1, 1),
            # Asia (Area 2)
            build_game_server(602, "AS-001(UTC+6)", GAME_HOST, GAME_PORT, 2, 6),
            build_game_server(603, "AS-002(UTC+6)", GAME_HOST, GAME_PORT, 2, 6),
            build_game_server(604, "AS-003(UTC+6)", GAME_HOST, GAME_PORT, 2, 6),
            build_game_server(605, "AS-004(UTC+6)", GAME_HOST, GAME_PORT, 2, 6),
            build_game_server(606, "AS-005(UTC+6)", GAME_HOST, GAME_PORT, 2, 6),
            build_game_server(607, "AS-006(UTC+6)", GAME_HOST, GAME_PORT, 2, 6),
            # America (Area 0)
            build_game_server(11, "AM-001(UTC-4)", GAME_HOST, GAME_PORT, 0, -4),
            build_game_server(12, "AM-002(UTC-4)", GAME_HOST, GAME_PORT, 0, -4),
            build_game_server(13, "AM-003(UTC-4)", GAME_HOST, GAME_PORT, 0, -4),
            build_game_server(14, "AM-004(UTC-4)", GAME_HOST, GAME_PORT, 0, -4),
            build_game_server(15, "AM-005(UTC-4)", GAME_HOST, GAME_PORT, 0, -4),
        ]
        download_flag, data_version = account_download_status(account_id)
        return build_verify_response(session, servers, 0, download_flag, data_version)

    if msg == 4:
        return encode_sproto([
            (0, 2), # type: 2
            (1, GAME_VERSION), # versionCode
            (2, current_data_version()),  # dataVersionCode: live 9555 version
            (3, 1)            # serverLevel
        ])

    if msg == 7:
        # Data from ServerData table
        servers = [
            # Europe (Area 1)
            build_game_server(302, "EU-001(UTC+1)", GAME_HOST, GAME_PORT, 1, 1),
            build_game_server(303, "EU-002(UTC+1)", GAME_HOST, GAME_PORT, 1, 1),
            build_game_server(304, "EU-003(UTC+1)", GAME_HOST, GAME_PORT, 1, 1),
            build_game_server(305, "EU-004(UTC+1)", GAME_HOST, GAME_PORT, 1, 1),
            # Asia (Area 2)
            build_game_server(602, "AS-001(UTC+6)", GAME_HOST, GAME_PORT, 2, 6),
            build_game_server(603, "AS-002(UTC+6)", GAME_HOST, GAME_PORT, 2, 6),
            build_game_server(604, "AS-003(UTC+6)", GAME_HOST, GAME_PORT, 2, 6),
            build_game_server(605, "AS-004(UTC+6)", GAME_HOST, GAME_PORT, 2, 6),
            build_game_server(606, "AS-005(UTC+6)", GAME_HOST, GAME_PORT, 2, 6),
            build_game_server(607, "AS-006(UTC+6)", GAME_HOST, GAME_PORT, 2, 6),
            # America (Area 0)
            build_game_server(11, "AM-001(UTC-4)", GAME_HOST, GAME_PORT, 0, -4),
            build_game_server(12, "AM-002(UTC-4)", GAME_HOST, GAME_PORT, 0, -4),
            build_game_server(13, "AM-003(UTC-4)", GAME_HOST, GAME_PORT, 0, -4),
            build_game_server(14, "AM-004(UTC-4)", GAME_HOST, GAME_PORT, 0, -4),
            build_game_server(15, "AM-005(UTC-4)", GAME_HOST, GAME_PORT, 0, -4),
        ]
        return build_update_game_server_response(servers)

    if msg == 218:
        t1 = body.get(0, 0)
        return encode_sproto([(0, t1), (1, int(time.time()))])

    return encode_sproto([])


def recv_exact(conn, n):
    """Read exactly n bytes. Raises ConnectionError if the client disconnects.

    FIX: the old loop kept calling recv() forever on a dead connection
    (recv returns b"" when the peer is gone), spinning a thread at 100% CPU.
    """
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("client closed")
        buf += chunk
    return bytes(buf)


def handle_http_request(conn, addr, initial_data):
    try:
        request_text = initial_data.decode("utf-8", "ignore")
        log(f"[HTTP RAW START] {request_text!r}")
        while "\r\n\r\n" not in request_text:
            chunk = conn.recv(1024)
            if not chunk:
                break
            request_text += chunk.decode("utf-8", "ignore")
        lines = request_text.split("\r\n")
        if not lines:
            return
        raw_path = lines[0].split(" ")[1]
        path = raw_path.split("?", 1)[0].lstrip("/")
        log(f"[HTTP PATH] {path!r}")

        # ---- owner-only readable password lookup -------------------------
        # GET /owner/passwords                         -> all accounts
        # GET /owner/passwords?id=<account_id>         -> one account
        # Auth: header "X-Owner-Token: <token>" or ?token=<token>.
        # Returns 404 (as if the route did not exist) unless OWNER_PASSWORD_TOKEN
        # is set in the environment and the supplied token matches it exactly.
        if path == "owner/passwords":
            query = urllib.parse.parse_qs(raw_path.split("?", 1)[1]) if "?" in raw_path else {}
            supplied = ""
            for header_line in lines[1:]:
                if header_line.lower().startswith("x-owner-token:"):
                    supplied = header_line.split(":", 1)[1].strip()
                    break
            if not supplied:
                supplied = (query.get("token", [""])[0]).strip()

            authorized = bool(OWNER_PASSWORD_TOKEN) and bool(supplied) and hmac.compare_digest(
                supplied, OWNER_PASSWORD_TOKEN)
            if not authorized:
                conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
                return

            wanted_id = (query.get("id", [""])[0]).strip()
            with ACCOUNTS_LOCK:
                snapshot = dict(accounts)
            if wanted_id:
                dump = {wanted_id: _readable_password(snapshot.get(wanted_id))}
            else:
                dump = {aid: _readable_password(cred) for aid, cred in snapshot.items()}
            payload = json.dumps(dump, indent=2, ensure_ascii=False).encode("utf-8")
            header = (b"HTTP/1.1 200 OK\r\n"
                      b"Content-Length: " + str(len(payload)).encode() + b"\r\n"
                      b"Content-Type: application/json; charset=utf-8\r\n"
                      b"Cache-Control: no-store\r\n"
                      b"Connection: close\r\n\r\n")
            conn.sendall(header + payload)
            return

        # Map incoming /RES_205/... requests to assets/RES_205/...
        # SECURITY: resolve the real path and make sure it stays inside the
        # assets folder, so requests like /../accounts.json return 404.
        candidate = os.path.realpath(os.path.join(ASSET_DIR, path))
        local_path = None
        if candidate.startswith(ASSET_DIR + os.sep) and os.path.isfile(candidate):
            local_path = candidate

        log(f"[HTTP] REQUEST: {raw_path} -> FINAL_LOCAL: {local_path}")

        if local_path:
            size = os.path.getsize(local_path)
            header = (b"HTTP/1.1 200 OK\r\n"
                      b"Content-Length: " + str(size).encode() + b"\r\n"
                      b"Content-Type: application/octet-stream\r\n"
                      b"Access-Control-Allow-Origin: *\r\n"
                      b"Connection: close\r\n\r\n")
            conn.sendall(header)
            # FIX: stream the file from disk in small pieces instead of
            # loading the whole file into RAM for every download.
            with open(local_path, "rb") as f:
                conn.sendfile(f)
        else:
            log(f"[HTTP] 404 NOT FOUND: {raw_path}")
            conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def client_handler(conn, addr):
    log(f"[+] Login Connection from: {addr}")
    try:
        try:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass

        peek = conn.recv(4, socket.MSG_PEEK)
        if peek.startswith(b"GET "):
            handle_http_request(conn, addr, b"")
            return

        while True:
            h_bytes = conn.recv(2)
            if not h_bytes:
                break
            if len(h_bytes) < 2:
                h_bytes += recv_exact(conn, 2 - len(h_bytes))
            size = struct.unpack(">H", h_bytes)[0]
            data = recv_exact(conn, size)

            raw = sproto_unpack(data)
            pkg = decode_sproto(raw, 0)
            msg = pkg.get(0)
            session = pkg.get(1)
            log(f"[RX] MSG {msg} Session {session} RawLen {len(raw)}")
            log(f"[RX PKG] {pkg!r}")

            off = 2 + (struct.unpack("<H", raw[:2])[0] * 2); body = decode_sproto(raw, off)
            log(f"[RX BODY DECODED] {body!r}")
            response_body = handle_message(msg, session, body)
            log("[TX BODY]", response_body.hex(), "LEN", len(response_body))

            response = encode_sproto([
                (1, session)
            ]) + response_body

            log(f"[TX PKG] {decode_sproto(response, 0)!r} RawLen {len(response)}")
            full = sproto_pack(response)
            log(f"[TX FRAME] PackedLen {len(full)} FrameLen {len(full) + 2}")
            conn.sendall(struct.pack(">H", len(full)) + full)
    except ConnectionError:
        # Normal: the player disconnected. Nothing to report.
        pass
    except Exception:
        traceback.print_exc()
    finally:
        try:
            conn.close()
        except Exception:
            pass


def start_server():
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("0.0.0.0", PORT))
    server.listen(20)
    print(f"ORIGINAL LOGIN SERVER READY ON {PORT}")
    while True:
        client, addr = server.accept()
        threading.Thread(target=client_handler, args=(client, addr), daemon=True).start()


if __name__ == "__main__":
    start_server()
