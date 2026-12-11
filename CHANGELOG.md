# Changelog

## 1.7.0
- **Faster OCR** (about 40 % less time per reading on the test set and on real screenshots, same accuracy):
  - text detection scales the image to the text size seen in the previous pass instead of always enlarging it (big game text is shrunk, small text is enlarged);
  - only the lines near the area are read; lines found farther away in the capture are skipped;
  - in live mode the wait between passes adapts to how fast a pass is (0.15-0.45 s instead of a fixed 0.45 s);
  - the offline translator is loaded and warmed up at start, so the first translation is not slower;
  - "Automatic" now keeps RapidOCR on the processor: with a game open it was faster than the graphics card.
- **My words**: in the history, select a word or a few words of the original and save them; GOCR translates them on their own and keeps the sentence where they appeared. The translation can be corrected, sent to the glossary, and the list exported as **Anki** cards (.txt) or for **Excel** (.csv).
- **Listen**: reads the original (or the selection) aloud with a Windows voice of its language.
- **Translation history**: the last 300 translations, searchable, with copy buttons (tray menu or Settings › General). Can be turned off.
- **Glossary**: names and terms that are never translated, or always translated the same way, with both translators.
- **Quick tray menu**: change the mode, the translator and the target language, or pause, without opening the settings.
- **Pin translation** (F9 by default, live mode): stops live mode and leaves the translation on screen.
- **Update notice**: checks GitHub once a day and shows a notification when a newer version is published (nothing is downloaded by itself).
- **Offline translator** (new default): OPUS-MT models run on your PC with CTranslate2. Around 0.05-0.3 s per text, no internet needed and never blocked. Each language pair (about 65-70 MB) downloads automatically the first time it is needed; pairs without a model go through English, and Google is used for languages that have no offline model and while a model downloads.
- The language of each text is detected with py3langid (French, German, Italian, Russian, Ukrainian... are told apart even in short menu texts); unclear short Latin text counts as English.
- Fixed: when the area grew to cover more words of a sentence (or fewer), live mode kept showing the translation of the previous, partial selection. Old translations are now reused only for the same words read slightly differently.
- Pieces of the same line that the text detector returns separately (sometimes cut in the middle of a word) are joined back into one line before translating.
- When a game keeps the graphics card busy, reading on it can take seconds: after two slow reads in a row GOCR switches RapidOCR back to the processor for the rest of the session.
- Text detection always runs on the processor; only recognition uses the graphics card, and only when it reads the test image exactly like the processor.
- RapidOCR can run on the **graphics card** (DirectML: NVIDIA, AMD or Intel). "Automatic" compares the processor and the graphics card when the engine loads and keeps the faster one.
- Translation problems in live mode are now written to the log, together with a timing summary (OCR and translation) every 30 seconds.
- `run_dev.bat` installs new dependencies by itself (shared `scripts/install_deps.bat`).

## 1.6.0
- License changed to GNU GPL v3.0 or later.
- RapidOCR now reads Cyrillic (Russian, Ukrainian, Belarusian, Bulgarian, Serbian...) with a bundled PP-OCRv5 model.
- The same model reads the Latin alphabet with correct spaces between words (`EXITGAME` now comes out as `EXIT GAME` directly).
- New "Alphabet" option for RapidOCR: Automatic (default), Latin and Cyrillic, or Chinese. In Automatic mode, lines that the Latin/Cyrillic model cannot read are read again with the Chinese model.

## 1.5.2
- Translation is more robust: if one Google endpoint fails, two others are tried, and the one that works is remembered.
- After all endpoints fail, requests pause for a few seconds so a temporary block can lift.
- The real cause of every translation failure is written to the log.
- Clearer live-mode messages (can't reach the translator / Google is limiting requests).
- New "Test" button in Settings › Translation.

## 1.5.1
- Only the text inside the area is translated: lines outside the frame are no longer added to complete the paragraph.
- A line counts when at least half of its height is inside the area.

## 1.5.0
- Everything in English: code, comments, logs, docs and scripts.
- Bilingual interface (English / Spanish) with a language selector; "Automatic" follows the Windows language.
- MIT license, third-party notices and a GitHub Actions build that publishes releases.

## 1.4.0
- Word-level selection: a small area translates only the words inside it; an area covering a whole line translates the whole paragraph.
- Fixed the area drifting away from the mouse on a second monitor (mixed scaling).

## 1.3.x
- Splits words glued together by OCR ("EXITGAME" -> "EXIT GAME"), tolerating unknown names and one misread letter.
- Adds the missing space after periods ("US.SURPRISE" -> "US. SURPRISE").
- New wheel controls: wheel = width and height, Alt = width, Ctrl = height, Shift = fine.
- The mouse wheel no longer changes combo boxes while scrolling the settings window.
- Whole paragraphs are translated even if the area only covers one of their lines.

## 1.2.x
- Live mode reuses previous OCR passes and translations: no re-translating when the mouse moves a little.
- Live mode with on/off: resize the area without holding the hotkey.
- Win+Shift+S / Print Screen include the translation; live mode pauses while snipping.
- Turning live mode off clears everything.

## 1.1.0
- Live mode (like a phone camera translator).
- The frame is never captured by the OCR; wider capture so words are not cut at the edges.

## 1.0.0
- First version: hold a hotkey, aim, release, and the translation is drawn over the original text.
