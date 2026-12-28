## Commands left to the developer

Don't run these yourself. Say what needs to run and give the exact command; the developer runs it.

- **Database changes**: anything that writes to a real database (local or production), such as `manage.py migrate`, `flush`, `loaddata`, `dbshell`, `dbbackup`/`dbrestore`, data fixes or scripts. Writing migration files (`makemigrations`) and running the test suite, which uses its own throwaway test database, are fine.
- **OS-level commands**: installing or removing packages (brew, apt, pip, pipenv, npm), starting, stopping or configuring services (`systemctl`, `launchctl`, nginx, gunicorn), crontab changes (including `manage.py crontab add`), `sudo`, and changes to system files, users or permissions.
