# Sharp text on a 32-inch 1080p screen

A 32-inch 1920×1080 screen has about 69 pixels per inch. A 15-inch 1920×1200
laptop has about 148. The same letter gets the same number of pixels on both,
but on the big screen each pixel is more than twice as wide, so every
half-lit pixel along the edge of a stroke is there to see. Nothing can add
pixels. What can be done is to waste none of them, and that is what the
display profiles do.

```
nyxus-board-32                       # auto: goes by the monitor
nyxus-board-32 --sharp               # the 32-inch TV profile, whatever the monitor
nyxus-board-32 --dpi-profile 4k      # auto, tv32, laptop or 4k
```

## The profiles

| | `tv32` | `laptop` | `4k` |
|---|---|---|---|
| auto picks it for | any other external monitor (`HDMI-*`, `DP-*`) | built-in panels (`eDP-*`, `LVDS-*`, `DSI-*`) | external, 3840×2160 and up |
| font size | 15pt at 1080 lines | 14pt | 30pt at scale 1, 15pt at scale 2 |
| stroke weight | Medium, linear blending | the font's own | Medium, linear blending |
| line height | trimmed, cell twice as high as wide | the font's own | trimmed |
| box lines | 2px | the font's own | the font's own (already 2px) |
| contrast | `crisp` | `standard` | `standard` |

To fix a profile for good, set `NYXUS_BOARD32_DPI_PROFILE=tv32` in the
session's environment. The watcher (`--autostart on`) picks one by monitor
each time it opens a board, or uses that variable. `--dpi-profile` on the
command line beats the variable.

`--font PT` (or `NYXUS_BOARD32_FONT`) beats the profile's size. A 15pt board
is about 147 columns wide where a 14pt one is 161, so a long task title may
be cut sooner; `--font 14` brings the columns back and keeps everything else.
In a small window the profile steps its size down by itself, so that the
cockpit keeps its right-hand column.

`--here` runs in a terminal that is already open, so its font and lines are
that terminal's. Only the contrast follows the profile there:
`nyxus-board-32 --here --sharp`.

## What each setting is for

Measured on Ghostty 1.4 with JetBrains Mono, from screenshots of the same
lines of text. *Soft* is how much of the ink sits in half-lit pixels (lower
is sharper). *Ink* is how much of the area is lit (higher is a heavier
stroke). Your font will give other numbers.

| regular weight | soft | ink |
|---|---|---|
| before: 14pt | 0.91 | 0.159 |
| 15pt | 0.87 | 0.167 |
| 15pt, Medium | 0.79 | 0.181 |
| 15pt, linear blending | 0.70 | 0.200 |
| `tv32`: 15pt, Medium, linear blending | 0.63 | 0.211 |

- **`font-size`**: always whole points, and at the usual scales one that is
  also whole pixels. 15pt is exactly 20 pixels, and a coding font's
  0.6-em advance is then exactly 12. At 14pt those are 18.67 and 11.2.
  Ghostty rounds the size to a whole pixel itself, so a size such as 10.5 or
  11.5 is not smeared; the rounding just moves strokes off the places the
  font was drawn for, and columns are no longer the width the letters want.
- **`font-style = Medium`** and **`alpha-blending = linear`**: thicker, more
  solid strokes for light text on a dark ground. A family with no Medium
  keeps its regular weight.
- **`font-thicken`** is *not* used. It is a real Ghostty option, but its
  documentation says macOS only, and on Linux it changes no pixel (compared
  screenshots are identical). The two settings above do its job.
- **`freetype-load-flags = hinting,no-force-autohint,no-autohint,no-monochrome,light`**:
  light hinting snaps strokes to pixel rows and leaves letter shapes and
  widths alone. `force-autohint` is a little sharper still, but it widens
  the cells of some fonts by a pixel and costs a dozen columns.
- **`adjust-cell-height`** and **`adjust-box-thickness`**: whole pixels, never
  percentages. A 12×24 cell has a true middle for a two-pixel line. Ghostty
  draws `─ │ ╭ ╮ ╰ ╯ █` itself, edge to edge, so borders meet without gaps.
- **`background-opacity = 1`**, **`background-blur = false`**,
  **`background-image-opacity = 0`**: nothing shows through the text.

Every option is checked with `ghostty +validate-config` before a window
opens. One your Ghostty does not know is left out, and the launcher says so.

The settings are passed twice, as flags and as a file
(`$XDG_RUNTIME_DIR/nyxus-board-32/ghostty-*.conf`, given with
`--config-file`). Ghostty reads files that your own config includes *after*
the command line, so a `font-size` or `background` in one of those would
otherwise win over the flags. The file is read last of all.

## Crisp contrast

`NYXUS_BOARD_CONTRAST=crisp` keeps the obsidian, plum and white, and lifts
the quiet tones: labels, old entries, borders, the empty part of a bar. Dim
plum on black is fine at 148 pixels per inch. At 69 it is a grey smudge.

- Text is at least 4.5:1 against what is behind it (WCAG AA). A colour a
  panel picks that is still too dim there is lifted just far enough.
- Panel borders are at least 3:1.
- The ASCII art keeps its own shading.

| | standard | crisp |
|---|---|---|
| faint text on glass | 2.3:1 | 5.9:1 |
| labels on glass | 6.1:1 | 10.2:1 |
| panel border on glass | 1.5:1 | 3.7:1 |

`NYXUS_BOARD_CONTRAST=standard` turns it off, `crisp` turns it on anywhere,
the laptop included.

## Hyprland: use a whole scale

```ini
# ~/.config/hypr/hyprland.conf
monitor = HDMI-A-1, 1920x1080@60, auto, 1     # 32-inch 1080p
monitor = DP-1, 3840x2160@60, auto, 2         # 4K
```

Use the screen's native mode, and a scale of exactly `1` or `2`. With 1.25 or
1.5 a pixel of the picture no longer has to land on a pixel of the panel, and
programs that cannot draw at that scale are stretched. If things are too
small at scale 1, make the font bigger, not the scale. The launcher says so
when it opens a board on a monitor with a fractional scale. To check:

```
hyprctl monitors | grep -E "Monitor| at |scale"
```

If your windows go see-through or dim when they lose focus, exempt the board,
which never has focus (Hyprland 0.53 and later):

```ini
windowrule = opacity 1.0 override 1.0 override, match:class ^com\.nyxus\.board32
windowrule = no_blur on, match:class ^com\.nyxus\.board32
windowrule = no_dim on, match:class ^com\.nyxus\.board32
```

## The TV itself

A TV treats its input as film unless told otherwise, and no setting on the
computer can undo that. In the TV's own menu:

1. **PC mode.** Name the HDMI input "PC", or pick the PC or Game picture mode.
   This turns off most of the processing.
2. **4:4:4 chroma.** Many TVs drop to 4:2:2 or 4:2:0, which keeps brightness
   sharp but halves the resolution of colour. Plum and rose text shows it
   first: coloured edges look smeared while white text looks fine. PC mode
   usually gives 4:4:4; on some sets it is called "HDMI UHD Color", "Input
   Signal Plus" or "HDMI enhanced format".
3. **Sharpness 0.** The control does not add detail, it draws halos around
   edges. On a few makes the neutral value is not 0 but the middle; pick the
   one where a white letter on black has no outline.
4. **Overscan off.** It is called "Just Scan", "Screen Fit", "1:1" or "Full
   Pixel". Overscan enlarges the picture by a few percent, so no pixel lines
   up with the panel any more.
5. Noise reduction, dynamic contrast and motion smoothing off.

A monitor has fewer of these. Check that its sharpness is at the neutral
value and that it runs at its native resolution.

## If it still looks soft

- `nyxus-board-32 --status` shows the size of the window in cells. After a
  relaunch the launcher prints the font and profile it used.
- `ghostty +show-face --string=A` shows which font really draws a letter.
- Compare a screenshot, viewed on the laptop, with the TV. If the screenshot
  is sharp, the cause is in the TV or the cable, not in the board.
