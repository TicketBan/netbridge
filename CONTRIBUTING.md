# Contributing

## Reporting a bug

Open an [issue](https://github.com/TicketBan/netbridge/issues) with your operating system, the NetBridge version and the text of the error.
Please remove passwords, private keys and anything else you would not publish.

## Changing the code

1. Fork the repository and create a branch.
2. Run `python -m pytest tests` before opening a pull request.
3. If you change text in the interface, update every file in `locales/`. The tests list what is missing.

`tools/screenshots.py` takes the README screenshots, using made-up data.

## Adding a language

1. Copy `locales/de.json` to `locales/<code>.json` and translate the values. The keys are the English text and stay as they are.
2. Keep placeholders such as `{0}` and tags such as `<b>`.
3. Add the language to `LANGS` in `i18n.py`.
4. Run the tests.
