# Copy rules for the interface

The words on screen follow one order of work: delete, then rename, then rewrite. A string that is deleted needs no
rule. `scripts/check_copy.py` checks the rules in the section "Rules a script can check" on every template, script and
page module; the rest need a reader.

## Before any word is written

1. Name what on the screen made the sentence necessary, and change that first.
2. Cover the string. If nothing is lost, delete it.
3. Could the string sit unchanged in another app? If yes, it says nothing here. Rewrite or delete it.

## One name for each thing

| Thing | The word | Never |
|---|---|---|
| One subtitle line | line | cue, quote, dialogue, subtitle (for a single line) |
| The picture taken from the video | frame | still, image, shot, picture, thumbnail |
| The words put on a frame | caption | text, subtitle, overlay |
| A captioned frame | meme | still, image, picture |
| Two to four frames stacked | strip | comic, panels, sequence |
| A short moving piece | GIF | clip, video, animation (the file type is an option, not a name) |
| The lines of a film or episode | script | transcript, dialogue, subtitles |
| The list of things made | Saved | history, gallery, kept, library |
| Narrowing results | Filter | facets, refine, narrow |
| The hidden choices on the editor | Options | advanced, more, settings, presets |
| A film or an episode | title | item, media, video |
| Reading subtitles so they can be searched | reading subtitles | indexing, crawling, scanning, processing |
| Can be searched | searchable | indexed, ready, available |

## One word for each action

| Action | The word | Never |
|---|---|---|
| Put the file on this device | Save | Download, Export, Keep |
| Put it on the clipboard | Copy | Copy image, Copy to clipboard |
| Hand it to another app | Share | Send, Post |
| Take it out of Saved | Remove | Delete, Discard |
| Empty a choice the person made (the Filter sheet, stored frames in Settings) | Clear | Reset, Wipe |
| Render a GIF | Make GIF | Render, Generate, Create, Export |
| Stop a render | Cancel | Stop, Abort |

## Rules a script can check

1. Buttons and links: verb first, 3 words or fewer, sentence case, no full stop. The script checks the length, the
   case and the full stop. It does not check that the first word is a verb, and a link inside running text is judged
   as a sentence.
   Words that only a screen reader gets (an aria-label, alt text, text hidden with the `vh` class) may run to 6 words.
   The 3-word limit is for visible button and link text. Every other rule still applies to them.
2. Labels and headings: 4 words or fewer, sentence case, no colon, no full stop.
3. A sentence: 20 words or fewer, one point.
4. Numbers are numerals. Time is written m:ss, or "2.4 s" for a length. Sizes as "1280 × 720". The script flags the
   numbers one to twelve written as words ("two frames") except in fixed phrases such as "one at a time".
5. None of these words: please, simply, just, easily, quickly, now, successfully, oops, sorry, invalid, we, our, your,
   click, utilise, in order to, etc.
6. None of these shapes: a trailing "-ing" clause after a comma; "not just X, but Y"; "serves as", "features",
   "offers" for "is" and "has"; a dash used as a pause.
7. None of these terms on the main path: WebP, preset, bitrate, codec, facet, index, crawl, cue, lane, cache, offset.
   They may appear in the closed Status section, with the plain word first. The templates of that section are listed
   at the top of the script.
8. Every word in the two tables above is used only as the tables say.

Sentence case means that only the first word and proper names start with a capital. The script keeps a short list of
names and fixed terms that keep theirs (Plexiac, Plex, GIF, MP4, Saved, Settings, Status, Options, Filter and the
other words in the tables, plus season and episode marks like "S1 E1").

The script leaves out of rule 8 the words "subtitle", "library", "more" and "settings", because "reading subtitles",
Plex libraries, "Show more" and the Settings page are all approved. Quoted names and paths are not checked.

Messages of the JSON API that only a hand-written call can reach (no screen sends that request) are listed in
`DEVELOPER_API_MESSAGES` at the top of the script, each with its reason, matched exactly. A message the interface can
show, such as the ones the send row, the GIF maker and the timing control display, follows every rule and is never
listed there.

A string that must break a rule can be approved in the allowlist at the top of the script. An entry is the exact
string with a one-line reason. Anything that differs by a character is checked as usual, so the list cannot hide new
text.

## Rules that need a reader

- Rule 3 also asks for no more than three nouns in a row, and a second rule applies to the space under a control: no
  sentence under a control, except where a wrong choice loses data, and then 12 words or fewer.
- An error says what happened and what to do, next to the thing that failed, in the label's own words, and keeps what
  was typed. "Couldn't make this GIF. The video file is missing." plus a button that tries again.
- An empty place has one sentence and at most one button. Never "Nothing found" while still searching.
- No confirmation for something that can be undone. Remove at once and offer Undo.
- A setting says what it does when on.
- Passive fragments such as "Saved" and "Copied" are fine.
- The interface keeps a straight face. The frames carry the jokes.
- Read each screen aloud in order. Anything nobody would say gets rewritten.
- The last sentence of a text does not restate what came before or reassure.
- Words on screen stay within the counts of the screen design (Start, Results and Scene have a word budget each).

## What these rules are not

They are not a detector, and passing them does not make a screen good. The aim is that someone can do the job without
reading. The test is a person who has not seen the app doing it.
