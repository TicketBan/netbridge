# Changelog

## 1.2.0

First public release.

- Folders are copied file by file. A file that fails is tried up to three times, then skipped.
- A transfer report lists the files that were not copied, with the reasons, and can retry only those.
- A dropped connection is restored during a transfer.
- An interrupted download never replaces an existing file with a partial one.
- The transfers panel shows overall progress, the current file, retries, speed and time left.
- The interface and the installer are available in 8 languages, chosen from the system language. English is the default.
- Linux packages: `.deb`, and an archive with an installer for other distributions.
- On Linux, the firewall is opened only for private address ranges.

## 1.1.0

- Connect without a password, by confirming a code on both computers.

## 1.0.0

- Windows installer.
- Network discovery, automatic SSH setup, and a two-pane file manager.
