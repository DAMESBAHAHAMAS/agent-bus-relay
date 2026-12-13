# Mac storage and software audit (read-only)

`mac_audit.py` inventories the Mac and classifies every item **RETAIN**, **REMOVE** or **REVIEW**, with size, dependencies, removal risk and recoverable space. It ends with one removal plan sorted by recoverable storage. **It changes nothing.**

## Run it on the Mac

```bash
cd ~/Developer/agent-bus-relay
git fetch origin claude/youthful-hopper-9cytcf
git show FETCH_HEAD:tools/mac-audit/mac_audit.py > ~/Desktop/mac_audit.py
python3 ~/Desktop/mac_audit.py
```

- Takes 5–20 minutes. The report opens at `~/Desktop/Mac-Audit-<timestamp>/report.md` (plus `inventory.csv` and `inventory.json`).
- For complete sizes, first give Terminal Full Disk Access: System Settings > Privacy & Security > Full Disk Access. Without it, some sizes are lower bounds (marked `≥`) and are listed under Gaps.
- macOS may ask once to let Terminal control "System Events". That permission is only used to read login items. Decline it, or pass `--no-login-items`, to skip that step.
- `--quick` skips the whole-home search for files over 1 GB.

## What it covers

Applications and their Library files, Library leftovers, caches, hidden folders, development environments (nvm, pyenv, conda, Rust, Go, Java, Android, Xcode), local AI models (Ollama, Hugging Face, LM Studio and others), Homebrew formulae and casks, git repositories (active or inactive, uncommitted work), downloads and files over 1 GB, launch agents and daemons, privileged helpers, login items, the largest resident processes, disk and snapshot status.

## Safety design

- Every command goes through an allowlist (`allowed()`): `du`, `df`, `mdls`, `find` without action flags, `brew --prefix|info`, `launchctl list`, `git log` and lock-free `git status`, `diskutil info`, `tmutil listlocalsnapshots`, `ps`, and one fixed System Events read. Anything else raises `PermissionError`. `test_mac_audit.py` proves the refusals.
- Protected regardless of other rules (always RETAIN, High risk):
  - OpenClaw (`~/.openclaw`, `ai.openclaw.*`) and the agent bus (`~/.agent-bus`, `com.damianknowles.*`)
  - credential stores (`~/.ssh`, `~/.zoho`, `~/.config/gh`, `~/.aws`, `~/Developer/local-credentials`, Keychains)
  - Claude and Codex
  - Zoho and WorkDrive TrueSync, and `~/Library/CloudStorage`, which is never searched
  - active repositories (commit within 90 days, uncommitted work, or used by a launchd job)
  - every path a production launchd job runs, including the Node version that runs OpenClaw
  - video production (`~/Movies`, `RAW`, `video-production`)
- Secrets are never read out:
  - launchd plists are read for Label and program path only, never `EnvironmentVariables`
  - `openclaw.json` is only searched for model names, and only yes/no is reported
- The removal plan follows the repository rule "archive instead of delete": items go to the Trash with a 7-day hold, and launchd plists go to an archive folder. Nothing runs until Damian approves IDs.

## Test

```bash
python3 tools/mac-audit/test_mac_audit.py
```
