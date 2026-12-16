# Moving the bot to another computer

Two scripts do the work. `prepare_move.ps1` packs the old computer and retires it.
`setup_pc.ps1` sets up the new one. **The bot must never run on two computers at once**: both
would trade the same accounts.

Allow 1 to 2 hours. Choose a time with no open trades; a weekend is ideal.

## You need

- A 64-bit Windows 10 or 11 computer that stays on, with at least 8 GB of memory and 20 GB free.
- A USB drive you keep to yourself. The package holds your database password and all your data:
  never send it by e-mail or chat, and don't put it in a shared folder.
- Your broker logins and your GitHub login. You type these yourself; no script asks for them.

## 1. Old computer

1. Close the **Trading workers** and **Trading API** windows.
2. In PowerShell, in the project folder (change `E:` to your USB drive):

   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts\prepare_move.ps1 -To E:\trading-move
   ```

It refuses while the bot runs, while a trade is open, or when the code is not on GitHub. Then it
switches automated trading off, makes a backup, packs it with your settings, and retires this
computer: the bot won't start here again. Nothing is deleted. To reverse it, first stop the bot
everywhere else, then run the script with `-Undo`.

## 2. New computer

1. Install both MT5 terminals from your brokers' websites, in separate folders. Log in to each
   **demo** account. Under Tools > Options > Charts, set "Max bars in chart" to Unlimited. Switch
   **Algo Trading** on.
2. Install Git, then download the project:

   ```powershell
   winget install --exact --id Git.Git
   ```

   Open a new PowerShell window:

   ```powershell
   git clone https://github.com/sifisorafaba-ui/Automated-Trading-Systems.git C:\dev\Automated-Trading-System
   ```

3. Copy `trading-move` from the USB drive to the computer, for example to `C:\trading-move`.
4. Go to the project folder and run the setup. `-Install` also installs Python and Docker Desktop:

   ```powershell
   cd C:\dev\Automated-Trading-System
   ```

   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts\setup_pc.ps1 -Package C:\trading-move -Install
   ```

   If it installs something, it stops and asks you to restart the computer. Open Docker Desktop
   once, accept its terms, and run the same command again. It is safe to run as often as needed.

The script checks the package, installs the exact package versions the bot was tested with, finds
the terminals, restores the data, runs every test and lists anything left to fix. **Automated
trading stays off.**

## 3. After the setup

1. With both terminals open:

   ```powershell
   .venv\Scripts\python.exe -m app.ops.move check --terminals
   ```

   It confirms each terminal is logged in to a demo account at the right broker, with Algo Trading
   on. It places no orders.
2. Start the bot and look at the dashboard's **Live status** page:

   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts\start_trading.ps1
   ```

3. Follow stage 1 of [DEMO_TEST_PLAN.md](DEMO_TEST_PLAN.md). Only then switch automated trading on.
4. Delete `C:\trading-move` and the copy on the USB drive.

## 4. The old computer, after a few good days

If it isn't yours, such as a work computer, remove everything personal:

1. Log out of both accounts in MT5, then uninstall both terminals.
2. Delete the project folder (it contains `.env`, `backups` and `data`) and any other copies of it.
3. In Docker Desktop, delete the container and the volume `automated-trading-system_pgdata`. **This
   erases the old database for good**, so check first that the new computer has your data.
4. Sign out of GitHub there (Windows Credential Manager > `git:https://github.com`).

## If something goes wrong

| Problem | What to do |
|---|---|
| The setup stops | Read the last line, fix that, run it again. Finished steps are kept |
| "older than the data" | Run `git pull` in the project folder, then the setup again |
| A package file is damaged | Copy the package again |
| Docker doesn't start | Open Docker Desktop and follow what it asks. Virtualisation may need switching on in the BIOS |
| The wrong terminal is set | Correct the path in `.env`. The bot refuses to run on the wrong broker |
| "unknown position ... another computer" | The bot found a trade it didn't make. Check that no other computer is running it |
| You want to go back | Stop the bot on the new computer, then `prepare_move.ps1 -Undo` on the old one. Trades made on the new computer are not in the old database |

## A VPS later

The steps are the same. Windows Server usually can't run Docker Desktop, so the database has to be
installed directly; the scripts don't support that yet.
