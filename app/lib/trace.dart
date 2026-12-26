/// What happens to a stream, step by step: to find out why a channel is slow, stops, or takes the app down with it.
/// Always kept, in memory and in a small file, so what came before a crash is there at the next start.
library;

import 'dart:collection';
import 'dart:convert';
import 'dart:io';

const appVersion = '1.0.0'; // pubspec.yaml's

final appLog = AppLog();
void trace(String what) => appLog.add(what);

class AppLog {
  static const kept = 1200, maxBytes = 1 << 20;
  static const _end = 'closed';

  final Queue<String> lines = Queue();

  /// The end of the last run's log, if that run stopped without being closed.
  List<String> crashed = const [];
  RandomAccessFile? _file; // kept open: opening it for each line takes 10 ms and more
  int _bytes = 0;

  void open(File file) {
    try {
      if (file.existsSync()) {
        final before = file.readAsLinesSync();
        if (before.isNotEmpty && !before.last.endsWith('  $_end')) crashed = before.sublist(before.length > 250 ? before.length - 250 : 0);
      }
      _file = file.openSync(mode: FileMode.write);
    } on Object catch (e) {
      add('no log file: $e'); // the app works without
    }
  }

  void add(String what) {
    final line = '${DateTime.now().toIso8601String().substring(11, 23)}  ${what.trimRight()}';
    lines.add(line);
    if (lines.length > kept) lines.removeFirst();
    final file = _file;
    if (file == null) return;
    try {
      var data = utf8.encode('$line\n');
      if (_bytes + data.length > maxBytes) {
        data = utf8.encode('${lines.skip(lines.length ~/ 2).join('\n')}\n');
        file
          ..truncateSync(0)
          ..setPositionSync(0);
        _bytes = 0;
      }
      file.writeFromSync(data);
      _bytes += data.length;
    } on Object {
      _file = null; // the disk is full, say: never a reason to stop playing
    }
  }

  void close() {
    add(_end);
    _file?.closeSync();
    _file = null;
  }

  /// Everything, to paste in a report. [host]: the server's address, which stays out of it.
  String report(String host, List<String> server) => [
        '--- app ---',
        'BoxDeck TV $appVersion on ${Platform.operatingSystem} ${Platform.operatingSystemVersion}, ${Platform.numberOfProcessors} processors',
        ...lines,
        if (crashed.isNotEmpty) ...['--- the run before, which stopped without being closed ---', ...crashed],
        '--- server ---',
        ...server,
      ].join('\n').replaceAll(host, 'SERVER');
}
