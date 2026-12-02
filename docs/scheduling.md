# Scheduling the daily load

What was built, how it works, how to rerun a date, and what it is not.

## What this is, and what it is not

A small sandbox that shows the ideas behind a workflow scheduler such as Oozie, Airflow or Control-M: a trigger, waiting for the day's file, retries, logs, a run history and exit codes. It was built with Python and Windows Task Scheduler on one laptop, against a separate sample environment.

It is not Oozie, Airflow or Control-M. There is no cluster, no dependency between jobs, no alerting and no high availability, and the laptop has to be on with the user logged in. Nothing runs on a schedule now: the test task was removed after the tests.

## The sched environment

- `APP_ENV=sched` selects `.env.sched`, which points to the local database `bank_sched`. The file is git-ignored like the other settings files.
- `src/run_daily.py` forces `sched` in its first lines, whatever `APP_ENV` says, so a wrongly configured task cannot touch dev, test or prod through it.
- `bank_sched` was seeded once with `src/ingest_csv.py` and `src/init_history.py` (with `APP_ENV=sched`), so it started like the other environments after the initial load: 1000 rows in `transactions_hist`.

## How a run works

`python src\run_daily.py` does four steps, and each step is written to the screen, to a log file and to a table:

| Step | What it does |
|---|---|
| EXPECT | Works out which file is due: the day after the latest daily file that was loaded successfully (read from `ingestion_audit`). On an empty history it starts at `--first-date` (default 2026-12-01). `--date` overrides it. |
| WAIT | If `data\daily\transactions_<date>.csv` is missing, retries `--retries` times (default 3) with `--delay` seconds between them (default 10). Then it stops with status NO_DATA ("no data available"). |
| LOAD | Runs `src\ingest_daily.py` for that file in its own process, with a 300 second time limit, and copies its output into the log. |
| VERIFY | Does not trust the exit code alone: it requires an audit row for this file with status SUCCESS. |

Exit codes: 0 success, 1 failure, 2 no data available. A real scheduler could retry later on 2 and raise an alert on 1.

The due date comes from what was loaded, not from the clock. After a failed day the next run asks for the same day again, and no day is skipped.

## Logs and run history

- `logs\run_daily_<run key>.log`: one file per run (git-ignored). The run key is the start time, for example `20261129_174724`. The folder is found from the script's own location, so it is the same wherever the task is started from.
- Table `job_runs` in `bank_sched`: `job_run_id`, `run_key`, `step`, `target_date`, `status`, `message`, `logged_ts`. One row per step, saved immediately, so a crash still leaves a trace.

Useful query for the next morning:

```
SELECT run_key, step, target_date, status, message
FROM job_runs ORDER BY job_run_id DESC LIMIT 20;
```

## Rerun a date

```
python src\run_daily.py --date 2026-12-03
```

- Loading the latest loaded day again is safe: every row is classified as unchanged and nothing changes.
- A date older than the latest loaded file is refused by the loader (a stale file would overwrite newer corrections).
- After a NO_DATA failure nothing needs repairing. The failed run left no audit row, so the next run asks for the same date again. This was tested: day 4 failed, and once its file arrived the next run loaded it and then asked for day 5.

## The Windows Task Scheduler task used in the tests

Registered with these parts (the same parts as a job in Oozie or Control-M):

```
$py = (Get-Command python).Source
$proj = "<path to the repository>"
$action = New-ScheduledTaskAction -Execute $py -Argument ('"{0}\src\run_daily.py"' -f $proj) -WorkingDirectory $proj
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration (New-TimeSpan -Minutes 12)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive
Register-ScheduledTask -TaskName "BankIngestion-RunDaily-SchedTest" -Action $action -Trigger $trigger -Settings $settings -Principal $principal
```

- Action: the full path of Python (not the Windows Store alias), the script path in quotes (the folder name has spaces), and its own working directory.
- Trigger: three firings five minutes apart, then it stops by itself.
- Settings: a missed start runs as soon as possible, a second copy never starts while one is running, a stuck run is killed after 10 minutes.
- User: the current Windows user, "only when logged on", so no password is stored anywhere.

## A real daily schedule (not run in this project)

The only change to the registration above would be the trigger, for example one firing at 06:00 every day: `New-ScheduledTaskTrigger -Daily -At 06:00`. Things to decide and test before relying on it:

- The runner waits only 30 seconds by default (3 retries, 10 seconds apart). A feed that can be hours late needs larger `--retries` and `--delay` values or more firings per day.
- The task runs only while the user is logged on. Running unattended on a server would need a stored password or a service account, which was deliberately avoided here.
- Nothing sends a message when a run fails. `LastTaskResult` in Task Scheduler and the `job_runs` table are the only records.

## How to stop it

```
Disable-ScheduledTask -TaskName "BankIngestion-RunDaily-SchedTest"
Unregister-ScheduledTask -TaskName "BankIngestion-RunDaily-SchedTest" -Confirm:$false
```

Disable keeps the task but stops it from firing. Unregister removes it.

## What was verified

- The task fired by itself three times, five minutes apart. It loaded day 2 and day 3 with no one touching anything, and the third run failed on day 4 with NO_DATA and exit code 2. Task Scheduler recorded `LastTaskResult` 2 and no further run was planned.
- The history built by the unattended loads is identical to the Dev, Test and Prod history (same row count, total and fingerprint).
- The runner works when started from another folder with full paths, and writes its logs into the project's `logs` folder.
- Recovery: when the missing file arrived, the next run loaded it, and the run after that asked for the following day.
- The test task was removed afterwards.
