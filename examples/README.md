# Examples

Three films that anyone may copy, convert and share, plus a script that downloads
them and turns them into graphic novels.

```bash
python examples/examples.py list                 # what's available
python examples/examples.py fetch                # download + MD5-check into examples/media/
python examples/examples.py build                # full books into examples/output/
python examples/examples.py samples              # excerpts + previews into examples/samples/
python examples/examples.py build sintel         # just one film
```

`examples/media/` and `examples/output/` are ignored by git. The films come straight
from their official homes (the Internet Archive and the Blender Foundation).

`build` makes three versions of each film:

| Build | Command it runs |
|---|---|
| `<film>_phone.pdf` / `.epub` | `vgn --video FILM --device phone --format both` |
| `<film>_kindle.epub` | `vgn --video FILM --device kindle` |
| `<film>_comic.pdf` | `vgn --video FILM --style halftone --cols 2 --rows 3 --width 640 --caption-bg outline` |

## The films

### Night of the Living Dead (1968)

* **License:** public domain in the United States. The film was released without a
  copyright notice, which under the US law of the time put it in the public domain
  on publication.
* **Source:** the Internet Archive, item `Night.Of.The.Living.Dead_1080p`
  (720p MP4, 96 minutes, 4:3).
* **Subtitles:** [`subtitles/night_of_the_living_dead.en.srt`](subtitles/night_of_the_living_dead.en.srt),
  a machine transcript of the public domain soundtrack made for this project with the
  open-source [Whisper](https://github.com/openai/whisper) speech recognition model
  (`small.en`). It is dedicated to the public domain under
  [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/). Machine transcripts
  make mistakes; corrections are welcome as pull requests. See
  [`subtitles/README.md`](subtitles/README.md) for how it was made.
* **What it shows:** an external `.srt`, a 4:3 black-and-white source, a full-length
  feature.

### Sintel (2010)

* **License:** [Creative Commons Attribution 3.0](https://creativecommons.org/licenses/by/3.0/).
  Credit: **© copyright Blender Foundation | www.sintel.org**
  (as asked on [durian.blender.org/sharing](https://durian.blender.org/sharing/)).
* **Source:** the Blender Foundation, `Sintel.2010.720p.mkv` (15 minutes, 2.35:1).
* **Subtitles:** the official English track embedded in the MKV, which vgn finds and
  extracts by itself. The file has ten languages; try `--sub-lang es` or `--sub-lang fr`.
* **What it shows:** automatic subtitle extraction, a wide source (five panels per
  phone page), long quiet stretches filled with interval frames.

### Tears of Steel (2012)

* **License:** [Creative Commons Attribution 3.0](https://creativecommons.org/licenses/by/3.0/).
  Credit: **(CC) Blender Foundation | mango.blender.org**
  (see [mango.blender.org/about](https://mango.blender.org/about)).
* **Source:** the Blender Foundation, `tears_of_steel_720p.mov` (12 minutes, 2.40:1)
  and the official `TOS-en.srt`.
* **What it shows:** a dialogue-heavy short with an official external subtitle file.

The Blender Foundation films' soundtracks are not used: vgn only takes still frames
and subtitle text.

## Samples in this folder

[`samples/`](samples/) holds short excerpts small enough to keep in the repository:

| File | Made with |
|---|---|
| `*_phone.pdf` | `--device phone --quality 45` on a few minutes of the film |
| `*_kindle.epub` | `--device kindle` on the same minutes |
| `*_preview.jpg` | four captioned panels, used in the main README |

The sample books and previews contain frames from the films, so they carry the
film's license: the Night of the Living Dead samples are public domain, and the
Sintel and Tears of Steel samples are CC BY 3.0 with the credits above. Our
transcript is CC0, and the code is MIT.

Run `python examples/examples.py samples` to rebuild them (after `fetch`).
