#!/bin/sh
# Creates the login role and the database of every line "<database> <user> <password file>" of ./databases. Safe to run again: what
# exists is kept and the password is set to the current value. Connects as the RDS master user (PG* variables, TLS verify-full).
set -eu
cd "$(dirname "$0")"

sql() { psql --no-psqlrc --quiet --set ON_ERROR_STOP=1 "$@"; }

while read -r database user password_file; do
  echo "database ${database}, user ${user}"

  sql --set db="$database" --set role="$user" <<'SQL'
SET client_min_messages TO warning;
SELECT format('CREATE ROLE %I LOGIN', :'role') WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = :'role') \gexec
-- the master user of RDS is not a superuser: it must be a member of a role to give it a database
GRANT :"role" TO CURRENT_USER WITH INHERIT TRUE, SET TRUE;
SELECT format('CREATE DATABASE %I OWNER %I', :'db', :'role') WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = :'db') \gexec
-- by default every role may connect to every database
REVOKE CONNECT, TEMPORARY ON DATABASE :"db" FROM PUBLIC;
SQL

  # psql's \password sends the server a SCRAM verifier, never the password itself. That matters here: the instance logs DDL statements
  # (log_statement is ddl) to CloudWatch. It asks twice and, without a terminal, reads the answers from stdin; its prompts are shown
  # only when it fails.
  pw="$(cat "$password_file")"
  if ! output="$(printf '%s\n%s\n' "$pw" "$pw" | sql --command "\\password ${user}" 2>&1)"; then
    echo "$output" >&2
    exit 1
  fi
done < databases

echo "all databases ready"
