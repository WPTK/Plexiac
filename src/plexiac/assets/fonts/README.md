# Bundled fonts

All fonts are under the SIL Open Font Licence 1.1; the licence texts sit next to them. No other font is bundled.
Captions use them as an ordered chain: a character is drawn by the first font that has it (see `font_chain` in
`plexiac/assets/__init__.py`). Colour emoji and Chinese, Japanese and Korean faces are not bundled.

| File | Used for | Version | Source | sha256 |
|---|---|---|---|---|
| `Anton-Regular.ttf` | captions | main | https://raw.githubusercontent.com/google/fonts/main/ofl/anton/Anton-Regular.ttf | `a4ba3a92350ebb031da0cb47630ac49eb265082ca1bc0450442f4a83ab947cab` |
| `NotoSans-Regular.ttf` | fallback for characters Anton lacks (Latin extended, Greek, Cyrillic) | 2.015 | https://github.com/notofonts/latin-greek-cyrillic/releases/download/NotoSans-v2.015/NotoSans-v2.015.zip, file `NotoSans/hinted/ttf/NotoSans-Regular.ttf` | `478c558ea716033cd60c03438f628dfa75694dcf6b5f6d505a2f05fd2b4f3823` |
| `NotoSansArabic-Regular.ttf` | Arabic | 2.013 | https://github.com/notofonts/arabic/releases/download/NotoSansArabic-v2.013/NotoSansArabic-v2.013.zip, file `NotoSansArabic/hinted/ttf/NotoSansArabic-Regular.ttf` | `bdff3e5659d67e67def05b33f749683b9376ae819d65d3dd62ac4640b3aaef48` |
| `NotoSansHebrew-Regular.ttf` | Hebrew | 3.001 | https://github.com/notofonts/hebrew/releases/download/NotoSansHebrew-v3.001/NotoSansHebrew-v3.001.zip, file `NotoSansHebrew/hinted/ttf/NotoSansHebrew-Regular.ttf` | `cdefaf8efd47045f6820928eba84db5bed7557539328952b5f828315485e02ee` |
| `NotoEmoji-Regular.ttf` | monochrome emoji (outline, takes the caption colour) | 3.000 | https://raw.githubusercontent.com/google/fonts/main/ofl/notoemoji/NotoEmoji%5Bwght%5D.ttf, the variable font, drawn at its default weight (400) | `de6c18832938afc99caf132b39d6a30a19bac7f2e812e28db2535b4608d27551` |

Licence texts:

- `OFL-Anton.txt`: https://raw.githubusercontent.com/google/fonts/main/ofl/anton/OFL.txt
- `OFL-NotoSans.txt`: https://raw.githubusercontent.com/notofonts/latin-greek-cyrillic/main/OFL.txt
- `OFL-NotoSansArabic.txt`: `OFL.txt` inside the Arabic release zip above
- `OFL-NotoSansHebrew.txt`: `OFL.txt` inside the Hebrew release zip above
- `OFL-NotoEmoji.txt`: https://raw.githubusercontent.com/google/fonts/main/ofl/notoemoji/OFL.txt

The Noto Sans repositories keep no font binaries in their trees, only in tagged release archives, hence the zips.
Noto Emoji (monochrome) is renamed from its upstream file name; its own release repository is no longer reachable, so
the copy in the Google Fonts repository (which lists version 3.000) is the source.
