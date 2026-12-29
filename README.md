# INKY Terminal • Pi Zero 2 W / 7.5-inch V2

Run as juni on inkypi. Stop any other display examples or older INKY processes.
Keep a normal SSH session available during setup. SPI should already work with
your Waveshare example. Extract into a staging directory outside ~/inky.

    bash install.sh
    journalctl -u inky-terminal -b -n 40 --no-pager
    python3 test_service.py

The installer uses system Python and APT, installs the two scripts in ~/inky,
backs up changed files with a ~ suffix, installs and enables the system unit
and restarts it. Save open work before reinstalling or restarting. The test
uses temporary mock hardware and its own socket. It does not drive the panel.
The service searches ~/e-Paper/RaspberryPi_JetsonNano/python/lib and then its
parent. The working directory for commands and drafts starts at ~/inky.

## Controls

F1 terminal, F2 dashboard, F3 clear, F4 draft, F5 redraw. Use the US keyboard
layout. Up/down recall commands, PgUp/PgDn scroll, Ctrl+C interrupts a job.
Use write story.txt, open story.txt or edit story.txt. Ctrl+S saves, Ctrl+X
saves and closes. F1/F2 save dirty text before switching away. Save frequently.
Ctrl+D on an empty terminal line or exit stops the service until started again
or rebooted. Commands run as juni without a controlling TTY. Use normal SSH
for interactive programs and password prompts.

From another computer run

    ssh -t juni@inkypi.local 'python3 ~/inky/inky-ssh.py'

Or run python3 ~/inky/inky-ssh.py in an existing SSH session. Ctrl+] detaches.
Use the Pi's address if mDNS is unavailable. Input only, no screen mirroring.
Both sources control the same shell. Avoid simultaneous typing. The service
grabs all /dev/input/by-id/*-event-kbd devices exclusively and rescans every
two seconds. Stop it over SSH to release the keyboards. Anyone with physical
keyboard access can run commands as juni. Socket access is owner-only.

## Pi acceptance checks

* Confirm the journal reports Display starting and Keyboard connected. Type
  write local.txt on USB, save and close. Unplug and reconnect the keyboard.
* Attach over SSH, type write remote.txt and some text, press Ctrl+S and
  detach. Continue locally. Verify the files in ~/inky from a normal SSH shell.
* Reboot after saving work. Check the initial full refresh and subsequent
  partial updates with SSH disconnected. Full refresh is due on the next
  render after 40 partial updates or 900 seconds. If the panel ghosts or
  partial mode looks wrong, use sudo systemctl edit inky-terminal and enter

      [Service]
      Environment=INKY_FULL_ONLY=1

  Then run sudo systemctl restart inky-terminal. Check logs with
  journalctl -fu inky-terminal. For keyboard problems inspect
  ls -l /dev/input/by-id/ and check for another process grabbing the keyboard.
* With no unsaved work, test restart by running
  sudo systemctl kill --kill-whom=main --signal=SIGKILL inky-terminal
  and checking for a fresh startup in the journal after five seconds.
* To disable autostart and release the display and USB keyboard run
  sudo systemctl disable --now inky-terminal

## Fast refresh build

Only one display transfer runs at once. Keys continue to update the application
while the panel is busy. Intermediate images are skipped. Identical frames
are suppressed unless a redraw is requested. Full refresh cadence stays at
40 partial updates or 900 seconds on the next changed frame.
All partial refreshes cover the entire panel. Old INKY_WINDOW settings
are ignored. Terminal and editor use a thin underline cursor. To log timings

    echo INKY_TIMING=1 >> ~/inky/refresh.conf
    sudo systemctl restart inky-terminal
    journalctl -fu inky-terminal

The last value for each setting wins. Use INKY_TIMING=0 to stop logging. Driver duration includes buffer conversion,
transfer and driver waits. It does not measure optical settling. Save before
each restart. Run python3 test_refresh.py from the extracted folder to run
the simulated burst test. Use the previous installer to roll back.
