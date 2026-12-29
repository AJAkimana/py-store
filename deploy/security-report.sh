#!/usr/bin/env bash
# SSH and server security report for a time range, from `journalctl -u ssh` (Ubuntu 24.04).
#
#   sudo ./security-report.sh                                     # last 24 hours
#   sudo ./security-report.sh --since "2026-12-01 00:00" --until "2026-12-02 00:00"
#   sudo ./security-report.sh --since "7 days ago" --top 30
#   sudo ./security-report.sh --since today --raw                 # also print the matching log lines
#
# --since/--until take anything `date -d` understands. Needs root (or the adm group) to read the
# journal and fail2ban's log. Read-only: it changes nothing.
#
# Sections:
#   1. Successful SSH logins (who, from where, which key) and sessions from `last`
#   2. Failed SSH attempts: totals, top source IPs, usernames tried (unknown and real accounts)
#   3. Scanner noise (bad banners, failed key exchange)
#   4. fail2ban: IPs banned in the range and banned right now
#   5. Other things to watch: sudo use and failures, su, account changes,
#      sensitive files changed in the range, listening ports now
# No pipefail: a grep that matches nothing must not stop the report
set -eu

SINCE="24 hours ago"
UNTIL="now"
TOP=15
RAW=0

usage() { sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

while [[ $# -gt 0 ]]; do
	case "$1" in
		--since) SINCE="$2"; shift 2 ;;
		--until) UNTIL="$2"; shift 2 ;;
		--top) TOP="$2"; shift 2 ;;
		--raw) RAW=1; shift ;;
		-h|--help) usage ;;
		*) echo "Unknown option: $1" >&2; usage 1 ;;
	esac
done

# Absolute times, so journalctl, `last` and the fail2ban log all use the same range
FROM=$(date -d "$SINCE" '+%Y-%m-%d %H:%M:%S') || { echo "Bad --since: $SINCE" >&2; exit 1; }
TO=$(date -d "$UNTIL" '+%Y-%m-%d %H:%M:%S') || { echo "Bad --until: $UNTIL" >&2; exit 1; }
if [[ "$FROM" > "$TO" ]]; then
	echo "--since ($FROM) is after --until ($TO)" >&2
	exit 1
fi
if [[ $EUID -ne 0 ]]; then
	echo "Note: not running as root; some sections may be empty. Use: sudo $0 $*" >&2
fi

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

heading() { printf '\n== %s ==\n' "$1"; }
# Count the values on stdin, most frequent first: "  count  value"
count_top() { sort | uniq -c | sort -rn | head -n "$TOP" | awk '{c=$1; $1=""; printf "  %6d %s\n", c, substr($0, 2)}'; }
none_if_empty() { local out; out=$(cat); if [[ -n "$out" ]]; then echo "$out"; else echo "  none"; fi; }

# Everything sshd logged in the range. On Ubuntu 24.04 the per-connection sshd processes run in
# ssh.service, so `-u ssh` has them all.
journalctl -u ssh --since "$FROM" --until "$TO" -o short-iso --no-pager -q > "$TMP/ssh.log" || true

printf 'Security report for %s\nPeriod: %s to %s (%s)\n' "$(hostname -f 2>/dev/null || hostname)" \
	"$FROM" "$TO" "$(date '+%Z')"

# ---------- 1. Successful logins ----------
# "Accepted publickey for deploy from 203.0.113.9 port 51234 ssh2: ED25519 SHA256:abc..."
grep -E 'sshd.*: Accepted ' "$TMP/ssh.log" > "$TMP/accepted.log" || true
heading "1. Successful SSH logins ($(wc -l < "$TMP/accepted.log"))"
awk '{
	for (i = 1; i <= NF; i++) {
		if ($i == "Accepted") method = $(i + 1)
		if ($i == "for") user = $(i + 1)
		if ($i == "from") ip = $(i + 1)
		if ($i == "ssh2:") key = $(i + 1) " " $(i + 2)
	}
	printf "  %s  %-12s from %-39s %s %s\n", $1, user, ip, method, key
}' "$TMP/accepted.log" | none_if_empty

printf '\n  By user and IP:\n'
awk '{for (i = 1; i <= NF; i++) { if ($i == "for") u = $(i + 1); if ($i == "from") ip = $(i + 1) } print u " from " ip}' \
	"$TMP/accepted.log" | count_top | none_if_empty

printf '\n  Sessions (last):\n'
last -F -s "$FROM" -t "$TO" 2>/dev/null | grep -vE '^(wtmp|$)' | sed 's/^/  /' | none_if_empty

# ---------- 2. Failed attempts ----------
# Unknown usernames:  "Invalid user admin from 198.51.100.7 port 40022"
# Real accounts:      "Connection closed by authenticating user root 198.51.100.7 port 40022 [preauth]"
#                     "Disconnected from authenticating user root 198.51.100.7 port 40022 [preauth]"
# Password guesses (only if password login is on): "Failed password for [invalid user] x from ..."
grep -E 'Invalid user ' "$TMP/ssh.log" > "$TMP/invalid.log" || true
grep -E '(Connection closed by|Disconnected from) authenticating user ' "$TMP/ssh.log" > "$TMP/realuser.log" || true
grep -E 'Failed (password|publickey|keyboard-interactive)' "$TMP/ssh.log" > "$TMP/failedauth.log" || true
grep -E 'maximum authentication attempts exceeded' "$TMP/ssh.log" > "$TMP/maxauth.log" || true

# Source IP of each failure: the word after "from", or after the username for "authenticating user"
{
	awk '{for (i = 1; i <= NF; i++) if ($i == "from") { print $(i + 1); break }}' "$TMP/invalid.log" "$TMP/failedauth.log"
	awk '{for (i = 1; i <= NF; i++) if ($i == "user") { print $(i + 2); break }}' "$TMP/realuser.log"
} > "$TMP/fail_ips.txt"

INVALID=$(wc -l < "$TMP/invalid.log")
REAL=$(wc -l < "$TMP/realuser.log")
FAILED_AUTH=$(wc -l < "$TMP/failedauth.log")
heading "2. Failed SSH attempts"
printf '  Unknown usernames: %d   Real accounts: %d   Failed password/key checks: %d   Max-auth disconnects: %d\n' \
	"$INVALID" "$REAL" "$FAILED_AUTH" "$(wc -l < "$TMP/maxauth.log")"
printf '  Distinct source IPs: %d\n' "$(sort -u "$TMP/fail_ips.txt" | grep -c . || true)"

printf '\n  Top source IPs:\n'
count_top < "$TMP/fail_ips.txt" | none_if_empty

printf '\n  Unknown usernames tried:\n'
# "Invalid user  from ..." (empty name) is shown as <empty>
awk '{for (i = 1; i <= NF; i++) if ($i == "user") { u = $(i + 1); if (u == "from") u = "<empty>"; print u; break }}' \
	"$TMP/invalid.log" | count_top | none_if_empty

printf '\n  Real accounts targeted (these usernames exist on the server):\n'
awk '{for (i = 1; i <= NF; i++) if ($i == "user") { print $(i + 1); break }}' "$TMP/realuser.log" | count_top | none_if_empty

printf '\n  Attempts per hour:\n'
cat "$TMP/invalid.log" "$TMP/realuser.log" | cut -c1-13 | sort | uniq -c \
	| awk '{printf "  %s:00  %6d\n", $2, $1}' | tail -n 48 | none_if_empty

# ---------- 3. Scanner noise ----------
heading "3. Scanners and broken connections"
grep -E 'banner exchange|kex_exchange_identification|Unable to negotiate|invalid format|Bad protocol version' \
	"$TMP/ssh.log" > "$TMP/noise.log" || true
printf '  Connections: %d\n' "$(wc -l < "$TMP/noise.log")"
grep -oE '(from |Connection from |with )[0-9a-fA-F.:]+ port' "$TMP/noise.log" | awk '{print $(NF - 1)}' | count_top | none_if_empty

# ---------- 4. fail2ban ----------
heading "4. fail2ban"
if command -v fail2ban-client >/dev/null 2>&1; then
	# Log lines start with "2026-12-02 09:14:03,123", so plain string comparison filters the range
	cat /var/log/fail2ban.log.1 /var/log/fail2ban.log 2>/dev/null \
		| awk -v from="$FROM" -v to="$TO" 'substr($0, 1, 19) >= from && substr($0, 1, 19) <= to' \
		| grep -E '\] (Ban|Unban) ' > "$TMP/f2b.log" || true
	printf '  Bans in the range: %d   Unbans: %d\n' "$(grep -c '] Ban ' "$TMP/f2b.log" || true)" \
		"$(grep -c '] Unban ' "$TMP/f2b.log" || true)"
	printf '  Banned in the range, by jail:\n'
	grep '] Ban ' "$TMP/f2b.log" | grep -oE '\[[a-z0-9_-]+\] Ban [0-9a-fA-F.:]+' | count_top | none_if_empty
	printf '\n  Banned right now:\n'
	for jail in $(fail2ban-client status 2>/dev/null | sed -n 's/.*Jail list:\s*//p' | tr ',' ' '); do
		fail2ban-client status "$jail" 2>/dev/null | sed -n "s/.*Banned IP list:\s*/  [$jail] /p"
	done | none_if_empty
else
	echo "  fail2ban-client not found"
fi

# ---------- 5. Other things to watch ----------
heading "5. Other things to watch"

printf '  sudo commands:\n'
journalctl -t sudo --since "$FROM" --until "$TO" -o short-iso --no-pager -q 2>/dev/null \
	| grep 'COMMAND=' | sed -E 's/^(\S+) \S+ sudo\[[0-9]+\]: +(\S+) : .*COMMAND=(.*)$/  \1  \2  \3/' \
	| tail -n 50 | none_if_empty

printf '\n  sudo failures (wrong password, not allowed):\n'
journalctl -t sudo --since "$FROM" --until "$TO" -o short-iso --no-pager -q 2>/dev/null \
	| grep -E 'authentication failure|incorrect password|NOT in sudoers|command not allowed' \
	| sed 's/^/  /' | none_if_empty

printf '\n  su and account changes (useradd, usermod, passwd, ...):\n'
journalctl -t su -t useradd -t usermod -t userdel -t groupadd -t groupmod -t gpasswd -t passwd -t chpasswd \
	--since "$FROM" --until "$TO" -o short-iso --no-pager -q 2>/dev/null | sed 's/^/  /' | none_if_empty

printf '\n  Sensitive files changed in the range:\n'
find /etc/passwd /etc/shadow /etc/group /etc/sudoers /etc/sudoers.d /etc/ssh/sshd_config /etc/ssh/sshd_config.d \
	/etc/crontab /etc/cron.d /var/spool/cron/crontabs /etc/systemd/system \
	/root/.ssh /home/*/.ssh \
	-newermt "$FROM" ! -newermt "$TO" 2>/dev/null \
	| while read -r path; do printf '  %s  %s\n' "$(date -r "$path" '+%Y-%m-%d %H:%M:%S')" "$path"; done | none_if_empty

printf '\n  Listening ports now (expect ssh, nginx 80/443, postgres on 127.0.0.1 only):\n'
ss -tulpnH 2>/dev/null | awk '{p = $7; sub(/^users:\(\("/, "", p); sub(/".*/, "", p); printf "  %-4s %-28s %s\n", $1, $5, p}' \
	| sort -u | none_if_empty

if [[ $RAW -eq 1 ]]; then
	heading "Raw sshd lines: successes and failures"
	cat "$TMP/accepted.log" "$TMP/invalid.log" "$TMP/realuser.log" "$TMP/failedauth.log" | sort
fi

printf '\nApp sign-ins (D2DTx Tracker): see the Security page, or run in the backend folder:\n'
printf '  .venv/bin/python manage.py login_report --since "%s" --until "%s"\n' "$FROM" "$TO"
