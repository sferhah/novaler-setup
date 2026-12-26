"""watch.py: the lists and channels the Watch page shows, with now/next from the EPG."""
import os
import types
import unittest

from boxstubs import EPG, FakeBox, ref
from BoxDeck import watch

FR2, TF1, GONE = ref(0x245A), ref(0x2460), ref(0x9999)


class WatchApi(unittest.TestCase):
    def setUp(self):
        self.box = FakeBox()
        self.box.channel(FR2, "FRANCE 2")
        self.box.channel(TF1, "TF1")
        self.box.favourites("userbouquet.fr.tv", ":: 19,2 E - TNT Fr ::", [FR2, GONE, TF1], markers=[(1, "Infos")])
        self.box.favourites("userbouquet.empty.tv", "Empty", [GONE])

    def tearDown(self):
        self.box.close()

    def test_lists_with_a_receivable_channel_and_clean_names(self):
        self.assertEqual(watch.bouquets(), {"bouquets": [{"file": "userbouquet.fr.tv", "name": "19,2 E - TNT Fr", "channels": 2, "iptv": 0, "icon": "satellite", "numbers": [1, 3]}]})

    def test_cable_and_terrestrial_channels_are_not_said_to_be_from_a_satellite(self):
        cable, aerial, aerial2 = ref(0x11, ns=0xFFFF0000), ref(0x12, ns=0xEEEE0000), ref(0x13, ns=0xEEEE2A1F)
        for r in (cable, aerial, aerial2):
            self.box.channel(r, "Local %s" % r[7:9])
        for name, refs in (("cable", [cable]), ("aerial", [aerial, aerial2, FR2]), ("both", [cable, aerial, FR2])):
            self.box.favourites("userbouquet.%s.tv" % name, name, refs)
        self.assertEqual({b["name"]: b["icon"] for b in watch.bouquets()["bouquets"]},
                         {"19,2 E - TNT Fr": "satellite", "cable": "cable", "aerial": "antenna", "both": "satellite"})
        items = watch.channels("userbouquet.both.tv")["items"]
        self.assertEqual([(i["icon"], i["badge"], i["sat"]) for i in items], [("cable", None, None), ("antenna", None, None), ("satellite", "19.2\u00b0E", 192)])

    def test_channels_sections_and_availability(self):
        items = watch.channels("userbouquet.fr.tv")["items"]
        self.assertEqual([(i["type"], i["name"], i.get("available")) for i in items],
                         [("channel", "FRANCE 2", True), ("section", "Infos", None),
                          ("channel", GONE, False), ("channel", "TF1", True)])
        self.assertEqual(items[0]["sat"], 192)

    def test_logos_by_reference_or_name(self):
        self.box.picon(FR2.replace("1:0:19:", "1:0:1:", 1))  # logos are usually named with service type 1
        open(os.path.join(self.box.picons, "tf1.png"), "wb").close()
        self.box.channel(ref(0x2461), "ARTE")
        self.box.favourites("userbouquet.logos.tv", "Logos", [FR2, TF1, ref(0x2461)])
        self.assertEqual([i["logo"] for i in watch.channels("userbouquet.logos.tv")["items"]],
                         ["picon/1_0_1_245A_440_1_C00000_0_0_0.png", "picon/tf1.png", None])

    def test_unknown_list_is_refused(self):
        with self.assertRaises(ValueError):
            watch.channels("userbouquet.nope.tv")

    def test_now_next_with_titles_repaired(self):
        EPG.nownext = {(FR2, 0): (1798000000, 3000, "T\u00c3\u00a9l\u00c3\u00a9matin"), (FR2, 1): (1798003000, 600, "JT")}
        fr2 = watch.channels("userbouquet.fr.tv")["items"][0]
        self.assertEqual(fr2["now"], {"begin": 1798000000, "duration": 3000, "title": "T\u00e9l\u00e9matin"})
        self.assertEqual(fr2["next"]["title"], "JT")
        e = watch.epg(FR2)
        self.assertEqual((e["name"], e["now"]["title"], e["next"]["title"]), ("FRANCE 2", "T\u00e9l\u00e9matin", "JT"))


    def test_a_viewer_who_vanished_is_noticed_within_a_minute(self):
        asked = []
        gone = types.SimpleNamespace(transport=types.SimpleNamespace(socket=types.SimpleNamespace(setsockopt=lambda *a: asked.append(a))))
        watch._notice_gone(gone)
        self.assertEqual(asked, [(6, 18, 60000)])
        watch._notice_gone(types.SimpleNamespace())  # no such connection: the stream goes on


if __name__ == "__main__":
    unittest.main()
