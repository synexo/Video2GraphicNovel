# Contributing

Thanks for helping out. Bug reports, fixes, subtitle corrections and new example
films are all welcome.

* **Set up:** `pip install -e ".[dev,server]"` and make sure `ffmpeg` is on your PATH.
* **Test:** `pytest`. Please add a test for a bug fix or a new option.
* **Style:** prose comments, lines around 90 characters, no new required dependencies
  without a good reason (optional ones are imported lazily).
* **Docs:** if you add or change an option, update `--help`, the README and
  `docs/DEVELOPMENT.md` in the same pull request.
* **Licensing:** contributions are accepted under the MIT License. Dependencies must
  be MIT-compatible (no GPL/AGPL Python libraries; ffmpeg is fine because it runs as
  a separate program). Example media must be public domain or under an open license
  that allows redistribution and modification, with the source and license recorded
  in `examples/catalog.json` and `examples/README.md`.

Corrections to `examples/subtitles/night_of_the_living_dead.en.srt` are especially
welcome: it's a machine transcript and is CC0, so just edit and send a pull request.
