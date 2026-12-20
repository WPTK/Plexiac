# Screenshots

These pictures show Plexiac running on a demo library made from the open film Tears of Steel (720p, with its official
English subtitles), cut into three parts so that the search page looks like a small show. The film is never stored in
this repository; only these screenshots are.

Credit: Tears of Steel, (CC) Blender Foundation | [mango.blender.org](https://mango.blender.org/), licensed under
[Creative Commons Attribution 3.0](https://creativecommons.org/licenses/by/3.0/).

To make them again, put `tears_of_steel_720p.mov`, its `.en.srt` and a `films.json` (see `scripts/demo_library.py`) in
`.local/demo-film/`, then run:

    python scripts/demo_library.py --data-dir .local/demo-data-film --from-dir .local/demo-film
    PLEXIAC_BROWSER_CHANNEL=msedge python scripts/screenshots.py --set public --data-dir .local/demo-data-film --out docs/img --port 7566
