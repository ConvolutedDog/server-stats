#!/usr/bin/env python3
"""
SSH Session Duration Calculator
- Parses SSH authentication logs (RHEL/CentOS /var/log/secure*,
  Debian/Ubuntu /var/log/auth.log*, or journald as a fallback)
- Calculates daily SSH login duration per user
- Supports debug mode for testing specific dates
"""

import os
import re
import sys
import csv
import gzip
from datetime import datetime, timedelta, time
from collections import defaultdict
from tempfile import NamedTemporaryFile
import argparse
import subprocess

# Log file name prefixes used by the common Linux distributions.
LOG_FILE_PREFIXES = ("secure", "auth.log")

TIMESTAMP_PATTERN = (
    r"(?:"
    r"\w{3}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2}"  # Classic syslog: "Dec  1 10:00:00"
    r"|"
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"  # ISO-8601
    r")"
)

SESSION_LINE_RE = re.compile(
    r"^(" + TIMESTAMP_PATTERN + r").*?"  # Timestamp
    r"(?:sshd|sshd-session)\[(\d+)\]:.*"  # Pid (newer OpenSSH logs "sshd-session")
    r"pam_unix\(sshd:session\): session (opened|closed)"  # Event type
    r" for user ([\w.-]+)",  # Username
    re.IGNORECASE,
)


def get_secure_logs():
    """Get list of SSH auth log files (including rotated/compressed ones)"""
    try:
        entries = os.listdir("/var/log")
    except OSError as e:
        raise RuntimeError(f"Failed to list /var/log: {e}")

    sorted_logs = sorted(
        f
        for f in entries
        if f.startswith(LOG_FILE_PREFIXES)
        and not f.endswith(".tmp")
        and os.path.isfile(os.path.join("/var/log", f))
    )
    for log in sorted_logs:
        print(f"Found log: {log}", flush=True)
    return sorted_logs


def run_command(cmd, timeout=60):
    """Run a command and return (returncode, stdout_bytes, stderr_bytes).

    Raises RuntimeError if the command cannot be started or times out.
    """
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
    except FileNotFoundError as e:
        raise RuntimeError(f"Command not found: {cmd[0]}: {e}")
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise RuntimeError(
            f"Command timed out after {timeout}s: {' '.join(cmd)}"
        )
    return proc.returncode, stdout, stderr


def read_log_file(log_file, timeout=60):
    """Read a (possibly compressed) log file via sudo, returning decoded text.

    Raises RuntimeError if the file cannot be read so that failures are never
    silently interpreted as "no logins".
    """
    path = os.path.join("/var/log", log_file)
    returncode, stdout, stderr = run_command(
        ["sudo", "-n", "cat", path], timeout=timeout
    )
    if returncode != 0:
        err = stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(
            f"Failed to read {path} (exit code {returncode}): {err}"
        )

    if log_file.endswith(".gz"):
        try:
            stdout = gzip.decompress(stdout)
        except OSError as e:
            raise RuntimeError(f"Failed to decompress {path}: {e}")

    return stdout.decode("utf-8", errors="replace")


def read_journal_logs(timeout=120):
    """Read SSH logs from journald when no file-based logs are available."""
    cmd = [
        "sudo",
        "-n",
        "journalctl",
        "--no-pager",
        "-o",
        "short-iso",
        "-u",
        "ssh",
        "-u",
        "sshd",
        "-u",
        "ssh.service",
        "-u",
        "sshd.service",
    ]
    try:
        returncode, stdout, stderr = run_command(cmd, timeout=timeout)
    except RuntimeError as e:
        if "Command not found" in str(e):
            return None
        raise
    if returncode != 0:
        err = stderr.decode("utf-8", errors="replace").strip()
        if returncode == 127 or "not found" in err.lower():
            return None
        raise RuntimeError(f"Failed to read sshd logs from journalctl: {err}")
    return stdout.decode("utf-8", errors="replace").splitlines()


def parse_timestamp(timestamp_str, year_override=None):
    """
    Parse log timestamp with optional year override

    Args:
        timestamp_str: Raw timestamp from log (e.g. "May  7 15:56:16" or
            "2026-12-01T10:00:00+08:00")
        year_override: Force specific year (for debugging), None to infer

    Returns:
        datetime object

    Raises:
        ValueError: If timestamp format is invalid
    """
    ts = timestamp_str.strip()
    try:
        # ISO-8601 timestamps (rsyslog RFC3339 / journald short-iso).
        if re.match(r"^\d{4}-\d{2}-\d{2}T", ts):
            iso = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
            # Normalize "+0800" to "+08:00" for Python 3.10 compatibility.
            iso = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", iso)
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is not None:
                # Convert to local time so dates match the server's day.
                dt = dt.astimezone().replace(tzinfo=None)
            if year_override:
                dt = dt.replace(year=year_override)
            return dt

        # Classic syslog timestamps have no year. Assume the current year,
        # but if that would place the timestamp in the future (e.g. reading
        # December logs on January 1st), fall back to the previous year.
        if year_override:
            year = year_override
        else:
            now = datetime.now()
            year = now.year

        for candidate_year in (year, year - 1) if not year_override else (year,):
            try:
                dt = datetime.strptime(
                    f"{candidate_year} {ts}", "%Y %b %d %H:%M:%S"
                )
            except ValueError:
                continue
            if year_override or dt <= datetime.now() + timedelta(days=1):
                return dt
        # Re-run to raise a useful error message for invalid input.
        return datetime.strptime(f"{year} {ts}", "%Y %b %d %H:%M:%S")
    except Exception as e:
        raise ValueError(f"Failed to parse '{timestamp_str}': {str(e)}")


def parse_lines(lines, source, sessions, year_override=None):
    """Parse SSH session events from an iterable of log lines."""
    matched = 0
    for line in lines:
        match = SESSION_LINE_RE.search(line)
        if match:
            timestamp_str, pid, action, username = match.groups()
            try:
                timestamp = parse_timestamp(timestamp_str, year_override)
                sessions[(username, pid)].append((timestamp, action))
                matched += 1
            except ValueError as e:
                sys.stderr.write(f"[WARN] {source}: {str(e)}\n")
    return matched


def parse_secure_logs():
    """
    Parse all SSH session events from auth logs

    Returns:
        dict { (username, pid): [(timestamp, action)] }
    """
    sessions = defaultdict(list)
    year_override = None
    log_files = get_secure_logs()
    total_matched = 0

    if log_files:
        for log_file in log_files:
            # Fail loudly if a log cannot be read (e.g. sudo needs a
            # password): otherwise the user would silently get zero minutes.
            content = read_log_file(log_file)
            total_matched += parse_lines(
                content.splitlines(), log_file, sessions, year_override
            )
    else:
        journal_lines = read_journal_logs()
        if journal_lines is not None:
            print("No auth log files found; reading SSH logs from journalctl")
            total_matched += parse_lines(
                journal_lines, "journalctl", sessions, year_override
            )
        else:
            raise RuntimeError(
                "No SSH authentication logs found in /var/log "
                "(secure* / auth.log*) and journalctl is unavailable"
            )

    if total_matched == 0:
        raise RuntimeError(
            "Parsed 0 SSH session events from the available logs; "
            "the log format or log source is likely unsupported"
        )

    return sessions


def calculate_daily_usage(sessions, target_date):
    """
    Calculate total SSH presence time per user for target date

    Args:
        sessions: Output from parse_secure_logs(), format: {(user, pid): [(timestamp, action)]}
        target_date: datetime.date object

    Returns:
        dict: {username: timedelta}
    """
    user_sessions = defaultdict(list)

    for (user, pid), events in sessions.items():
        events.sort(key=lambda x: x[0])

        open_time = None
        for ts, action in events:
            if ts.date() != target_date:
                continue

            if action == "opened":
                open_time = ts
            elif action == "closed" and open_time:
                user_sessions[user].append((open_time, ts))
                open_time = None

        # Handle unclosed sessions.
        if open_time:
            # Assuming the session lasts until 23:59:59 or the current
            # time (if the day has not ended).
            end_time = (
                datetime.combine(target_date, time(23, 59, 59))
                if target_date < datetime.now().date()
                else datetime.now()
            )

            user_sessions[user].append((open_time, end_time))

    # Merge.
    result = {}
    for user, intervals in user_sessions.items():
        if not intervals:
            continue

        # Merge overlapping time periods.
        sorted_intervals = sorted(intervals, key=lambda x: x[0])
        merged = [sorted_intervals[0]]

        for current_start, current_end in sorted_intervals[1:]:
            last_start, last_end = merged[-1]

            if current_start <= last_end:
                # Time periods overlap, merge.
                merged[-1] = (last_start, max(last_end, current_end))
            else:
                merged.append((current_start, current_end))

        # Calculate the total duration.
        total = sum((end - start).total_seconds() for start, end in merged)
        result[user] = timedelta(seconds=total)

    return result


def get_all_users():
    """Get all system users with UID >= 1000"""
    import pwd

    return {
        entry.pw_name
        for entry in pwd.getpwall()
        if 1000 <= entry.pw_uid <= 60000
    }


def generate_report(daily_usage, target_date):
    """Print formatted usage report"""
    print(
        f"\nSSH Login Duration Report for {target_date.strftime('%Y-%m-%d')}",
        flush=True,
    )
    print("=" * 50)
    print("{:<20} {:<10}".format("Username", "Minutes"))
    print("-" * 30)

    all_users = get_all_users()
    for user in sorted(all_users):
        minutes = daily_usage.get(user, timedelta()).total_seconds() / 60
        print("{:<20} {:<10.2f}".format(user, minutes))


def get_existing_usernames(csv_file):
    """Get list of existing usernames from CSV file header"""
    if not os.path.exists(csv_file):
        return []

    with open(csv_file, "r") as f:
        reader = csv.reader(f)
        headers = next(reader, [])
        return headers[1:]  # Exclude first column ('date')


def write_to_csv(daily_usage, target_date, overwrite=False):
    """Write login data to CSV file with dynamic header management"""
    this_dir = os.path.dirname(os.path.abspath(__file__))
    csv_file = os.path.join(this_dir, "..", "ssh_login_minutes.csv")

    # Get existing and current usernames
    existing_usernames = get_existing_usernames(csv_file)
    current_usernames = list(daily_usage.keys())

    # Merge username lists
    all_usernames = existing_usernames + [
        user for user in current_usernames if user not in existing_usernames
    ]

    # Prepare row data
    row_data = {"date": target_date.strftime("%Y-%m-%d")}
    for username in all_usernames:
        if username in daily_usage:
            minutes = daily_usage[username]
            row_data[username] = round(
                (
                    minutes.total_seconds() / 60
                    if isinstance(minutes, timedelta)
                    else float(minutes)
                ),
                2,
            )
        else:
            row_data[username] = 0.00

    fieldnames = ["date"] + all_usernames

    # Use temp file in same directory to avoid cross-device issues
    temp_file = None
    try:
        # Create temp file in same directory as target
        temp_path = os.path.join(
            os.path.dirname(csv_file), f"temp_{os.path.basename(csv_file)}"
        )
        temp_file = open(temp_path, "w", newline="")

        writer = csv.DictWriter(temp_file, fieldnames=fieldnames)
        writer.writeheader()

        should_append_row_data = True

        # Copy existing data if file exists
        if os.path.exists(csv_file):
            with open(csv_file, "r") as infile:
                reader = csv.DictReader(infile)
                for row in reader:
                    # If the date we want to update has been in the csv, either owing to our
                    # pull request or push, we should skip the appending of row_data
                    # (unless explicitly recalculating an existing row).
                    if row["date"] == row_data["date"]:
                        should_append_row_data = False
                        if overwrite:
                            writer.writerow(
                                {
                                    u: row_data.get(u, 0.00)
                                    for u in fieldnames
                                }
                            )
                            continue

                    new_row = {"date": row["date"]}
                    for username in all_usernames:
                        new_row[username] = row.get(username, 0.00)
                    writer.writerow(new_row)

        # Write new data
        if should_append_row_data:
            writer.writerow(row_data)
        temp_file.close()

        # Atomic rename within same filesystem
        os.replace(temp_path, csv_file)

    except Exception as e:
        # Clean up temp file if error occurs
        if temp_file and not temp_file.closed:
            temp_file.close()
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)
        raise e


def sort_csv_by_date():
    """Sort CSV file by date column (first column)"""
    this_dir = os.path.dirname(os.path.abspath(__file__))
    csv_file = os.path.join(this_dir, "..", "ssh_login_minutes.csv")

    # Read CSV file
    with open(csv_file, "r", encoding="utf-8") as f:
        reader = csv.reader(f)
        rows = list(reader)

    # Extract header and data rows
    header = rows[0]
    data_rows = rows[1:]

    # Sort data by first column (date) using datetime for proper sorting
    # Handle potential parsing errors with try-except
    def get_date_key(row):
        try:
            return datetime.strptime(row[0], "%Y-%m-%d")
        except ValueError:
            # If date format is invalid, return a distant future date
            return datetime(9999, 12, 31)

    sorted_data = sorted(data_rows, key=get_date_key)

    # Write to output file if specified
    with open(csv_file, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(sorted_data)


def parse_existing_csv():
    this_dir = os.path.dirname(os.path.abspath(__file__))
    base_dir = os.path.join(this_dir, "..")

    csv_path = os.path.join(base_dir, "ssh_login_minutes.csv")
    if not os.path.exists(csv_path):
        raise FileNotFoundError(f"{csv_path} not found")

    # Read all dates from the CSV file
    dates = []
    with open(csv_path, "r", encoding="utf-8") as f:
        reader = csv.reader(f)
        for row in reader:
            if row[0] == "date":
                continue
            dates.append(row[0])

    # Transfer string to datetime objects
    date_objects = [datetime.strptime(date, "%Y-%m-%d") for date in dates]

    # Find the min and yesterday dates
    start_date = min(date_objects)
    end_date = datetime.strptime(
        (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d"), "%Y-%m-%d"
    )

    # Full region of dates from start_date to yesterday
    all_dates = []
    current_date = start_date
    while current_date <= end_date:
        all_dates.append(current_date)
        current_date += timedelta(days=1)

    # Find missing dates
    missing_dates = []
    for date in all_dates:
        if date not in date_objects:
            missing_dates.append(date.strftime("%Y-%m-%d"))

    # Output missing dates
    print("\nMissing dates:")
    for i, date in enumerate(missing_dates, 1):
        print(f"{i}. {str(date)}")

    return missing_dates


def parse_zero_dates():
    """Find existing dates whose values are all zero so they can be repaired
    once the correct logs are available."""
    this_dir = os.path.dirname(os.path.abspath(__file__))
    csv_path = os.path.join(this_dir, "..", "ssh_login_minutes.csv")
    if not os.path.exists(csv_path):
        return []

    yesterday = datetime.now().date() - timedelta(days=1)
    zero_dates = []
    with open(csv_path, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            try:
                date = datetime.strptime(row["date"], "%Y-%m-%d").date()
                values = [
                    float(v)
                    for k, v in row.items()
                    if k != "date" and v not in (None, "")
                ]
            except (ValueError, KeyError):
                continue
            if date <= yesterday and all(v == 0 for v in values):
                zero_dates.append(date.strftime("%Y-%m-%d"))
    return zero_dates


def main():
    parser = argparse.ArgumentParser(
        description="Calculate daily SSH login duration per user",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--date",
        help="Target date (YYYY-MM-DD), defaults to yesterday",
        default=(datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d"),
    )
    parser.add_argument(
        "--no-add-missing-dates",
        help="Do not add missing dates in the CSV file",
        action="store_true",
        default=False,
    )

    args = parser.parse_args()
    add_missing_dates = not args.no_add_missing_dates

    try:
        # Parse logs (with optional debug timestamp override)
        sessions = parse_secure_logs()

        # Calculate usage for target date or missing dates
        if not add_missing_dates:
            target_date = datetime.strptime(args.date, "%Y-%m-%d").date()
            daily_usage = calculate_daily_usage(sessions, target_date)

            # Generate report
            generate_report(daily_usage, target_date)

            # Write to CSV
            write_to_csv(daily_usage, target_date, overwrite=True)
            sort_csv_by_date()
        else:
            # Parse existing CSV to find missing dates
            missing_dates = parse_existing_csv()
            missing_set = set(missing_dates)

            # Also repair existing all-zero rows (e.g. written while the
            # server logs were unreadable) if the logs now contain data.
            # Only consider dates covered by the available log files.
            event_dates = [
                ts.date() for events in sessions.values() for ts, _ in events
            ]
            min_log_date = min(event_dates) if event_dates else None
            zero_dates = [
                d
                for d in parse_zero_dates()
                if d not in missing_set
                and (
                    min_log_date is None
                    or datetime.strptime(d, "%Y-%m-%d").date() >= min_log_date
                )
            ]
            print(
                f"Log coverage starts at {min_log_date}; "
                f"repairing {len(zero_dates)} zero-value date(s)",
                flush=True,
            )
            dates_to_process = sorted(missing_set | set(zero_dates))

            # Calculate and add each missing date
            for date_str in dates_to_process:
                target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
                daily_usage = calculate_daily_usage(sessions, target_date)

                is_missing = date_str in missing_set
                if not is_missing and not daily_usage:
                    # No log data for this day; keep the existing row.
                    continue

                # Generate report
                generate_report(daily_usage, target_date)

                # Write to CSV
                write_to_csv(
                    daily_usage, target_date, overwrite=not is_missing
                )
                sort_csv_by_date()
    except Exception as e:
        sys.stderr.write(f"[ERROR] {str(e)}\n")
        sys.exit(1)


if __name__ == "__main__":
    main()
