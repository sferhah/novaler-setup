# BoxDeck TV

The app of BoxDeck, the receiver's plugin, and of any server that answers as [docs/PROTOCOL.md](../docs/PROTOCOL.md) says. It watches the receiver's channels without a browser: the same as BoxDeck's Watch page, and it reconnects by itself.
In progress: Windows, Android (7 or later) and Android TV / Google TV, then iOS. A receiver needs the BoxDeck plugin.

- `lib/relay.dart`: fetches the stream for the player, on this device only: one quality of an IPTV channel, why a
  channel fails, and an end to connections that went silent.
- `lib/watch.dart`: what is watched, and keeping it playing. No screens.
- `lib/find.dart`: finds the receivers of the home network for the first screen, by asking each address (nothing to install or set).
- `lib/logins.dart`: who watches on which receiver; the logins, kept encrypted by the system, and the certificates the person trusts.
- `lib/players/`: the video libraries behind one small interface: fvp (used) and media_kit (`--player=media_kit`).
- `lib/ui/`: the screens.
- `lib/i18n.dart`, `lang/`: the texts, in the first of the device's languages that is there (one file each; the English text is the key). In
  the code, `tr('A whole sentence with {0}', [value])`. `python ../tools/i18n.py --app` says what is missing, and with `--export` or
  `--import` a sheet for Excel. A file whose `"name"` is empty isn't finished: it isn't used. Arabic mirrors the screens and the arrows.

A click on a channel plays it. On a computer the picture fills the window, as on a television, and the lists are over it: a second
click on the channel, a click on the picture or Esc puts them away; a click, Left or Enter brings them back. Without them, up and
down change the channel. A channel's number, typed at any time but in the search, plays it after a short pause, or with Enter; Esc forgets it. F or a double click is the full screen. The window has no bar
of its own: its buttons come over the picture with the mouse, and its top, or the lists' titles, move it. On a phone or a tablet, the second click is the full screen.
On a phone the lists come from the side (the title above the channels), and Back leaves the full screen. In the background the
app stops the stream, so the receiver's tuner is free; it starts again when the app comes back.

On a television (the same package: it notices by itself; `--tv` shows these screens on a computer) everything works with the remote.
It starts in the lists, over the last channel's picture:

| Key | Full screen | In the lists |
|---|---|---|
| Up, down | Previous, next channel | Move |
| OK | Shows the channels | Plays the channel, once more: full screen; opens the list |
| Left | Shows the channels | From the channels to the lists |
| Right | What is on now | From the lists to the channels; there, plays the channel in full screen |
| CH+, CH- | Next, previous channel | A page up, down |
| 0 to 9 | The channel with that number, after a short pause or with OK; Back forgets it | The same |
| Back | Shows the channels | Twice: leaves the app (the receiver's tuner is free then) |

The quality, another user or server, and the log are under the lists.

With BoxDeck, a user is one of its IPTV profiles: they get its lists and qualities, and can only watch. Without a user, everything is
shown, and the password is root's, if the receiver asks for one. The app remembers the users and receivers it was used with: the
button under the lists changes between them. A user's login lasts as long as it is used (a year without ends it), root's 30 days; the password itself is never kept. Outside the home
network, type the receiver's HTTPS address. A certificate no known authority vouches for (BoxDeck's
own) must be accepted first: its fingerprint is on BoxDeck's Security screen.

What the app asks of a receiver: [docs/PROTOCOL.md](../docs/PROTOCOL.md). To try it without one: `python tools/testserver.py`,
then `--server=127.0.0.1` (that is how every kind of failure can be seen, without disturbing the TV).

    flutter test
    flutter run -d windows
    flutter build apk --release --target-platform android-arm,android-arm64

The Microsoft Store's package is `dist/BoxDeckTV.msix`, made in `app/` with `dart run msix:create` (the `msix` package; its settings
are in `pubspec.yaml`). Delete `build/windows/x64/runner/Release` first: everything in that folder goes in. It isn't signed, since the Store does that:
to try it here, unpack it with `makeappx unpack`, then `Add-AppxPackage -Register FOLDER\AppxManifest.xml` (Windows' developer mode). Each version sent
to the Store needs a higher number, in `pubspec.yaml` and `lib/trace.dart`.

Many television sticks are 32-bit (`android-arm`), even recent ones; phones are `android-arm64`.

Android needs its SDK in a folder without spaces that can be written to (`flutter config --android-sdk FOLDER`). For now the
package is signed with this computer's debug key: good for trying, not for publishing.

To find out why a channel is slow or stops, press the log button beside the app's name, then "Copy log":
each step of the stream, the player library's own messages, the server's half, and the end of the last run if it crashed
(kept in `log.txt`, in the app's data folder). To try things: `--server=ADDRESS` (or `"--server=ADDRESS USER"`) (for this start only) and `--muted`.
