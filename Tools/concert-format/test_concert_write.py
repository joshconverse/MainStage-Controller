#!/usr/bin/env python3
"""Tests for keyed_archive.py and concert_write.py.

    python3 Tools/concert-format/test_concert_write.py

Uses the repo's Church.concert fixture. The comparison against MainStage's own Assign & Map output also
needs ~/Desktop/Church FOH Example.concert (or FOH_EXAMPLE_CONCERT) and is skipped without it.
"""
from __future__ import annotations

import copy
import filecmp
import json
import os
import plistlib
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import concert_write as cw  # noqa: E402
import registrations  # noqa: E402
from keyed_archive import Encoder, Obj, Ref, decode, encode, plain  # noqa: E402

REPO = os.path.dirname(os.path.dirname(HERE))
FIXTURE = os.path.join(REPO, "Packages/FOHCore/Tests/FOHMacKitTests/Fixtures/Church.concert")
ASSIGNMENTS = os.path.join(HERE, "fixtures/church-assignments.json")
# A concert MainStage re-saved after the writer filled it (Church FOH Live 2, without its impulse responses).
MS_SAVED = os.path.join(HERE, "fixtures/mainstage-saved.concert")
MS_LMF = "C0E63B33-4183-4A99-8CBE-3140784EFAF2"    # Lead vox › SSLChannel › LMF Gain (FOH In 1-16 ch 1 CC 26)
MS_MUTE = "84AD0D07-8D03-41EA-A01C-1FCD6A213EA0"   # Master Mute, a hand-made Assign & Map (FOH Global ch 1 CC 1)
PLUGIN_PORT_UIDS = {"source": -2051801880, "destination": -2051801881}


def plists(bundle):
    """The concert's and every patch's data.plist (the bundle root's data.plist is window state)."""
    for dirpath, _dirs, files in os.walk(os.path.join(bundle, "Concert.patch")):
        for f in files:
            if f == "data.plist":
                yield os.path.join(dirpath, f)


def load_layout(bundle):
    return cw.Layout(bundle).archive


def quiet(*_args, **_kw):
    pass


def ident_name(k):
    """uuidString of a decoded WsPluginIdentity (stored as NSString or NSMutableString)."""
    name = plain(k).get("uuidString") if hasattr(k, "fields") else None
    return name.get("NS.string") if isinstance(name, dict) else name


def load_json(path):
    with open(path) as f:
        return json.load(f)


def plugin_assignments(bundle, positions, strip_name="Lead vox", cc_start=1):
    """Assignments with only plugin-port rows on one concert-level strip: {plugin position: [parameter IDs]}."""
    rows, cc = [], cc_start
    for position, ids in positions.items():
        for pid in ids:
            rows.append({"role": "plugin.%d.%s" % (position, pid), "label": pid, "port": "FOH Plugins 1", "channel": 1, "cc": cc,
                         "target": "plugin", "pluginPosition": position, "pluginName": "Pro-Q 3", "parameterID": pid,
                         "parameterName": pid, "kind": "continuous", "invert": False, "bus": None, "value": None})
            cc += 1
    return {"show": "test", "ports": {"FOH Plugins 1": PLUGIN_PORT_UIDS},
            "strips": [{"key": "in/1", "name": strip_name, "mainStage": {"level": "concert", "stripName": strip_name}, "roles": rows}]}


def renumber_table_chunks(cst_path, by=1):
    """Move a .cst's trailing chunks up, as MainStage did to a concert's Master.cst (0x0b/0x0d/0x0e → 0x0c/0x0e/0x0f)."""
    cst = cw.ChannelStripFile(cst_path)
    for c in cst.chunks:
        cid = int.from_bytes(c[0][18:22], "little")
        if cid != 0xFFFFFFFF and cid >= 0x0B:
            header = bytearray(c[0])
            header[18:22] = (cid + by).to_bytes(4, "little")
            c[0] = bytes(header)
    cst.save()


def drop_from_table(bundle, identity_name):
    """Leave a control in data.plist and the layout but not in the concert's .cst table, as a writer that couldn't
    find the table did: MainStage loads it without attaching it."""
    concert = cw.Patch(os.path.join(bundle, "Concert.patch", "data.plist"))
    table = concert.table()
    table.remove(identity_name)
    table.save()


def role_port_assignments(cc_ids, strip_name="Lead vox"):
    """Plugin-parameter rows on a role port (FOH In 1-16), where controls aren't assumed to be ours."""
    a = plugin_assignments(MS_SAVED, {2: cc_ids}, strip_name)
    for r in a["strips"][0]["roles"]:
        r["port"] = "FOH In 1-16"
        r["channel"] = 16     # a channel the fixture doesn't use
        r["cc"] += 100
    a["ports"] = {"FOH In 1-16": {"source": 1695955555, "destination": -1912009418}}
    return a


class RoundTrip(unittest.TestCase):
    def test_data_plists_survive_plistlib(self):
        for path in list(plists(FIXTURE)) + [os.path.join(FIXTURE, "data.plist")]:
            original = cw.load_plist(path)
            again = plistlib.loads(plistlib.dumps(original, fmt=plistlib.FMT_BINARY, sort_keys=False))
            self.assertEqual(original, again, path)

    def test_mapping_blobs_survive_the_codec(self):
        count = 0
        for path in plists(FIXTURE):
            store = cw.Patch(path).store
            for key, blob in store.items():
                tree = decode(plistlib.loads(blob))
                self.assertEqual(plain(tree), plain(decode(plistlib.loads(encode(tree)))), key)
                count += 1
        self.assertGreater(count, 20)

    def test_channel_strip_files_reassemble_byte_for_byte(self):
        count = 0
        for dirpath, _dirs, files in os.walk(FIXTURE):
            for f in files:
                if f.endswith(".cst"):
                    path = os.path.join(dirpath, f)
                    with open(path, "rb") as fh:
                        self.assertEqual(cw.ChannelStripFile(path).data(), fh.read(), path)
                    count += 1
        self.assertGreater(count, 5)

    def test_appending_leaves_the_layout_intact(self):
        archive = load_layout(FIXTURE)
        before = plain(decode(copy.deepcopy(archive)))
        enc = Encoder(archive["$objects"])
        enc.uid(Obj("WsPluginIdentity", None, {"uuidString": Ref("TEST"), "autogenerated": True}))
        self.assertEqual(before, plain(decode(archive)))


class MatchesMainStage(unittest.TestCase):
    """The writer's objects match what MainStage itself saves. The reference is a concert MainStage re-saved after the
    writer filled it (Church FOH Live 2), which also holds a hand-made Assign & Map (Master Mute)."""

    def setUp(self):
        self.concert = cw.Patch(os.path.join(MS_SAVED, "Concert.patch/data.plist"))
        self.real = self.concert.mapping_of(MS_LMF)

    def generated(self, event=None):
        f, c = self.real.fields, self.real["channelID"]
        chan = Obj("MAChannelID", ["MAChannelID", "NSObject"], {k: Ref(c[k].v) for k in ("aliasIndex", "type", "index")})
        saved = (f["kHasSavedValueKey"], f["kSavedValueFloatKey"], f["kSavedValueDoubleKey"])
        return cw.mapping("plugin", inst=f["kGInstIDKey"], chan=chan, param=20, slot=2, saved=saved,
                          event=event if event is not None else self.real["inputControlEvent"])

    def test_mapping_object(self):
        # MainStage saves the input event in its generic form (Assign & Map writes the learned one; both load), so the
        # event is taken from the reference; every other field, and its inline/reference encoding, must match.
        self.assertEqual(plain(self.real, strict=True), plain(self.generated(), strict=True))

    def test_mapping_blob_round_trips_through_plistlib(self):
        blob = cw.encode({"root": cw.ns_array([self.generated()])})
        again = decode(plistlib.loads(blob))["root"]["NS.objects"][0]
        self.assertEqual(plain(self.generated(), strict=True), plain(again, strict=True))

    def test_concert_mapping_table_lives_in_master_cst(self):
        table = self.concert.table()
        self.assertEqual(os.path.basename(table.cst.path), "Master.cst")
        actions = {k.replace("\x01IDENTITY:", "") for k in self.concert.patch_mappings}
        self.assertEqual(table.identities(), {k.replace("\x01IDENTITY:", "") for k in self.concert.store} - actions,
                         "everything but actions (Master Mute) is in the table")

    def test_layout_entries(self):
        tree = decode(load_layout(MS_SAVED))["HardwareSetup"]
        for kind, d in {"input": tree["controllerMapping"], "output": tree["outputControllerAssignment"]}.items():
            idx = [ident_name(k) for k in d["NS.keys"]].index(MS_LMF)
            want = plain(d["NS.objects"][idx], strict=True)
            port = cw.port_dict(1695955555 if kind == "input" else -1912009418, "FOH In 1-16", kind == "input")
            got = plain(cw.controller(port, 1, 26, want["value"], kind), strict=True)
            self.assertEqual(want, got, kind)

    def test_layout_registrations(self):
        """The four other places a hidden control lives in the layout (missing them, MainStage drops it)."""
        tree = decode(load_layout(MS_SAVED))
        hw, proxy = tree["HardwareSetup"], tree["proxyEngineNode"]

        def entry(d, name=MS_LMF):
            idx = [ident_name(k) for k in d["NS.keys"]].index(name)
            return d["NS.keys"][idx], d["NS.objects"][idx]

        def model(name):
            identity, _ = entry(hw["controllerMapping"], name)
            found = [m for m in tree["OnScreenObjects"]["PluginModels"]["NS.objects"] if m.fields.get("pluginIdentity") is identity]
            self.assertEqual(len(found), 1)
            return identity, found[0]

        # Assign & Map leaves controlName empty (as the writer does); a re-save fills in the factory's name. Both load.
        identity, made = model(MS_MUTE)
        self.assertEqual(plain(made, strict=True), plain(cw.invisible_control(identity, made["shelfUUID"]), strict=True))
        identity, resaved = model(MS_LMF)
        ours = cw.invisible_control(identity, resaved["shelfUUID"])
        ours.fields["controlName"] = Ref("WsInvisibleScreenControlFactory")
        self.assertEqual(plain(resaved, strict=True), plain(ours, strict=True))
        self.assertEqual(plain(entry(hw["globalSettings"])[1], strict=True), plain(cw.ns_dict([("outputEnabled", True)]), strict=True))
        self.assertEqual(plain(entry(proxy["uiPluginDataDict"])[1], strict=True), plain(cw.masked_dictionary(), strict=True))
        stored = entry(proxy["parameterMappingMap"]["storeDict"])[1]
        null = cw.null_mapping()
        null.fields["kHasSavedValueKey"] = True   # a saved value, which MainStage fills in when it saves
        self.assertEqual(plain(stored, strict=True), plain(cw.ns_array([null]), strict=True))
        # The null mapping is one object shared by every hardware-assigned control.
        other = entry(proxy["parameterMappingMap"]["storeDict"], MS_MUTE)[1]
        self.assertIs(other["NS.objects"][0], stored["NS.objects"][0])

    def test_master_mute_action_matches_the_hand_made_one(self):
        real = self.concert.mapping_of(MS_MUTE)
        self.assertEqual(plain(real, strict=True), plain(cw.action_mapping(cw.MASTER_MUTE_ACTION), strict=True))
        loose = decode(plistlib.loads(self.concert.patch_mappings["\x01IDENTITY:" + MS_MUTE]["\x01NUMBER:0"]))["root"]
        self.assertEqual(plain(loose, strict=True), plain(cw.action_mapping(cw.MASTER_MUTE_ACTION), strict=True),
                         "patchMappings holds the action itself, not wrapped in a list")


class SameRegistrationsAsMainStage(unittest.TestCase):
    """A generated control appears in exactly the places a MainStage-saved one does."""

    def test_plugin_and_channel_strip_controls(self):
        want = registrations.registrations(MS_SAVED, MS_LMF)
        self.assertEqual(len(want), 10, "a concert-level control: 6 layout places, storeDict, UI record (key and identity), table")
        tmp = tempfile.mkdtemp(prefix="concert-write-")
        try:
            dst = os.path.join(tmp, "One.concert")
            written, _ = cw.write(plugin_assignments(MS_SAVED, positions={2: ["315", "316"]}), MS_SAVED, dst, log=quiet)
            self.assertEqual(len(written), 2)
            for *_x, ident, _saved in written:
                self.assertEqual(registrations.registrations(dst, ident), want)
        finally:
            shutil.rmtree(tmp)

    def test_master_mute(self):
        """Ours adds "Send Value to" (two layout places) to what the hand-made one has."""
        hand = registrations.registrations(MS_SAVED, MS_MUTE)
        self.assertTrue(any("patchMappings" in p for p in hand))
        tmp = tempfile.mkdtemp(prefix="concert-write-")
        try:
            dst = os.path.join(tmp, "Mute.concert")
            written, _ = cw.write(load_json(ASSIGNMENTS), FIXTURE, dst, strips={"master/1"}, log=quiet)
            ident = next(i for _s, row, cls, *_r, i, _sv in written if cls == "action")
            ours = registrations.registrations(dst, ident)
            extra = {p for p in ours - hand}
            self.assertTrue(hand <= ours)
            self.assertEqual({p.split("<")[0] for p in extra},
                             {"layout.HardwareSetup.outputControllerAssignment", "layout.HardwareSetup.globalSettings"})
        finally:
            shutil.rmtree(tmp)


class Sync(unittest.TestCase):
    """The writer is a sync: kept when matching, re-pointed when a plugin moved, removed when nothing wants it."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="concert-sync-")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def write(self, assignments, src, name):
        dst, report = os.path.join(self.tmp, name + ".concert"), {}
        written, skipped = cw.write(assignments, src, dst, log=quiet, report=report)
        return dst, written, skipped, report

    def test_stale_plugin_controls_are_removed_and_nothing_else(self):
        a, written, _, _ = self.write(plugin_assignments(MS_SAVED, {2: ["315", "316"]}), MS_SAVED, "A")
        stays, goes = written[0][5], written[1][5]
        b, again, _, report = self.write(plugin_assignments(MS_SAVED, {2: ["315"]}), a, "B")
        self.assertEqual(again, [])
        self.assertEqual([n for _k, n in report["removed"]], [goes])
        self.assertEqual([n for *_x, n in report["kept"]], [stays])
        self.assertEqual(registrations.registrations(b, goes), set(), "gone from every place it was registered")
        self.assertEqual(len(registrations.registrations(b, stays)), 10)
        for other in (MS_LMF, MS_MUTE):   # role-port and hand-made controls are never removed
            self.assertEqual(registrations.registrations(b, other), registrations.registrations(MS_SAVED, other))

    def test_strips_not_written_this_run_keep_their_plugin_controls(self):
        a, written, _, _ = self.write(plugin_assignments(MS_SAVED, {2: ["315"]}), MS_SAVED, "A")
        unlinked = plugin_assignments(MS_SAVED, {2: ["315"]}, strip_name="No such strip")
        b, _, skipped, report = self.write(unlinked, a, "B")
        self.assertTrue(skipped)
        self.assertEqual(report["removed"], [], "still assigned, just not found this run")

    def test_moved_plugin_is_re_pointed(self):
        a, written, _, _ = self.write(plugin_assignments(MS_SAVED, {2: ["315"]}), MS_SAVED, "A")
        ident = written[0][5]
        moved = plugin_assignments(MS_SAVED, {3: ["315"]})   # the same address; the plugin is now in slot 3
        b, again, _, report = self.write(moved, a, "B")
        self.assertEqual(again, [])
        self.assertEqual([r[5] for r in report["repointed"]], [ident])
        fresh, written_fresh, _, _ = self.write(moved, MS_SAVED, "Fresh")
        concert_b = cw.Patch(os.path.join(b, "Concert.patch/data.plist"))
        concert_f = cw.Patch(os.path.join(fresh, "Concert.patch/data.plist"))
        self.assertEqual(cw.spec_of(concert_b.mapping_of(ident)), cw.spec_of(concert_f.mapping_of(written_fresh[0][5])))
        self.assertEqual(cw.spec_of(concert_b.table().mapping(ident)), cw.spec_of(concert_b.mapping_of(ident)), "table agrees")
        self.assertEqual(len(registrations.registrations(b, ident)), 10)
        _c, _w, _s, third = self.write(moved, b, "C")
        self.assertEqual((len(third["kept"]), third["repointed"], third["removed"]), (1, [], []))

    def test_finds_the_table_when_mainstage_renumbers_its_chunks(self):
        shifted = os.path.join(self.tmp, "Shifted.concert")
        subprocess.run(["/usr/bin/ditto", MS_SAVED, shifted], check=True)
        renumber_table_chunks(os.path.join(shifted, "Concert.patch/Master.cst"))
        cst = cw.ChannelStripFile(os.path.join(shifted, "Concert.patch/Master.cst"))
        self.assertEqual((cst.mappings_id, cst.lookup_id), (0x0E, 0x0F))
        b, written, _, _ = self.write(plugin_assignments(shifted, {2: ["315"]}), shifted, "B")
        self.assertEqual(len(registrations.registrations(b, written[0][5])), 10, "in the .cst table as well")
        after = cw.ChannelStripFile(os.path.join(b, "Concert.patch/Master.cst"))
        self.assertEqual((after.mappings_id, after.lookup_id), (0x0E, 0x0F), "written back under the same ids")

    def test_controls_mainstage_never_attached_are_replaced(self):
        a, written, _, _ = self.write(plugin_assignments(MS_SAVED, {2: ["315"]}), MS_SAVED, "A")
        dead = written[0][5]
        drop_from_table(a, dead)
        b, again, _, report = self.write(plugin_assignments(MS_SAVED, {2: ["315"]}), a, "B")
        self.assertEqual([r[2] for r in report["replaced"]], [dead])
        self.assertEqual(len(again), 1)
        fresh = again[0][5]
        self.assertNotEqual(fresh, dead)
        self.assertEqual(registrations.registrations(b, dead), set(), "the dead one is gone everywhere")
        self.assertEqual(len(registrations.registrations(b, fresh)), 10)
        _c, third, _s, settled = self.write(plugin_assignments(MS_SAVED, {2: ["315"]}), b, "C")
        self.assertEqual((third, settled["replaced"], settled["removed"]), ([], [], []))

    def test_a_new_send_control_starts_at_the_sends_level(self):
        concert = cw.Patch(os.path.join(MS_SAVED, "Concert.patch/data.plist"))
        _pos, lead = concert.channel("Lead vox")
        sends = [s for s in lead.get("Channel_sends") or [] if isinstance(s, dict) and "sendOutputIndex" in s]
        self.assertTrue(sends, "the fixture's Lead vox has a send")
        level, bus = sends[0]["sendVolume"], sends[0]["sendOutputIndex"] + 1
        row = {"role": "send.3.level", "label": "Send 3 level", "port": "FOH In 1-16", "channel": 16, "cc": 120, "target": "sendLevel",
               "pluginPosition": 0, "pluginName": "Channel strip", "parameterID": "@send3.level", "parameterName": "Send 3 level",
               "kind": "continuous", "invert": False, "bus": bus, "value": 0}   # the bridge's cache says 0: it mustn't win
        a = {"show": "test", "ports": {"FOH In 1-16": {"source": 1695955555, "destination": -1912009418}},
             "strips": [{"key": "in/1", "name": "Lead vox", "mainStage": {"level": "concert", "stripName": "Lead vox"}, "roles": [row]}]}
        b, written, _, _ = self.write(a, MS_SAVED, "B")
        m = cw.Patch(os.path.join(b, "Concert.patch/data.plist")).mapping_of(written[0][5])
        self.assertTrue(m.fields["kHasSavedValueKey"])
        self.assertAlmostEqual(m.fields["kSavedValueFloatKey"], level, places=5)

    def test_dead_controls_nothing_wants_are_removed_live_ones_kept(self):
        a, written, _, _ = self.write(role_port_assignments(["315", "316"]), MS_SAVED, "A")
        live, dead = written[0][5], written[1][5]
        drop_from_table(a, dead)
        unlinked = role_port_assignments([])
        b, _again, _, report = self.write(unlinked, a, "B")
        self.assertEqual([n for _k, n in report["removed"]], [dead])
        self.assertEqual(registrations.registrations(b, dead), set())
        self.assertEqual(len(registrations.registrations(b, live)), 10, "a role-port control may be the user's: kept")
        for other in (MS_LMF, MS_MUTE):
            self.assertEqual(registrations.registrations(b, other), registrations.registrations(MS_SAVED, other))

    def test_master_mute_is_kept_when_hand_made(self):
        """Church FOH Live 2's own Master Mute (FOH Global ch 1 CC 1) is the one the assignments want."""
        rows = [{"role": "mix.mute", "label": "Mute", "port": "FOH Global", "channel": 1, "cc": 1, "target": "mute",
                 "pluginPosition": 0, "pluginName": "Channel strip", "parameterID": "@mute", "parameterName": "Mute",
                 "kind": "toggle", "invert": False, "bus": None, "value": None}]
        master = {"show": "test", "ports": {"FOH Global": {"source": 1695955558, "destination": -1912009415}},
                  "strips": [{"key": "master/1", "name": "Master", "mainStage": {"level": "concert", "stripName": "Master"}, "roles": rows}]}
        (uid, _ch, _cc), = [k for k, (name, _auto) in cw.Layout(MS_SAVED).owners().items() if name == MS_MUTE]
        master["ports"]["FOH Global"]["source"] = uid
        _b, written, skipped, report = self.write(master, MS_SAVED, "B")
        self.assertEqual((written, skipped), ([], []))
        self.assertEqual([n for *_x, n in report["kept"]], [MS_MUTE])

    def test_in_place_backs_up_and_replaces(self):
        concert, backups = os.path.join(self.tmp, "Live.concert"), os.path.join(self.tmp, "backups")
        subprocess.run(["/usr/bin/ditto", MS_SAVED, concert], check=True)
        assignments = plugin_assignments(MS_SAVED, {2: ["315", "316"]})
        report = cw.sync_in_place(assignments, concert, backups, log=quiet)
        self.assertTrue(report["changed"])
        self.assertEqual(os.path.dirname(report["backup"]), backups)
        self.assertEqual(filecmp.dircmp(report["backup"], MS_SAVED).diff_files, [], "the backup is the original")
        for *_x, ident, _saved in report["written"]:
            self.assertEqual(len(registrations.registrations(concert, ident)), 10)
        self.assertEqual([f for f in os.listdir(self.tmp) if f.startswith(".")], [], "no scratch copy left behind")

        again = cw.sync_in_place(assignments, concert, backups, log=quiet)
        self.assertEqual((again["changed"], again["backup"]), (False, None))
        self.assertEqual(len(os.listdir(backups)), 1, "nothing to change, no new backup")
        self.assertEqual([f for f in os.listdir(self.tmp) if f.startswith(".")], [])

    def test_in_place_keeps_only_the_newest_backups(self):
        concert, backups = os.path.join(self.tmp, "Live.concert"), os.path.join(self.tmp, "backups")
        subprocess.run(["/usr/bin/ditto", MS_SAVED, concert], check=True)
        os.makedirs(os.path.join(backups, "Live copy 20200101-000000-000.concert"))   # another concert's backup
        for ids in (["315"], ["316"], ["315"], ["316"]):
            self.assertTrue(cw.sync_in_place(plugin_assignments(MS_SAVED, {2: ids}), concert, backups, keep=2, log=quiet)["changed"])
        names = os.listdir(backups)
        self.assertEqual(len(names), 3)
        self.assertIn("Live copy 20200101-000000-000.concert", names)

    def test_in_place_failure_leaves_the_concert_alone(self):
        concert, backups = os.path.join(self.tmp, "Live.concert"), os.path.join(self.tmp, "backups")
        subprocess.run(["/usr/bin/ditto", MS_SAVED, concert], check=True)
        with mock.patch.object(cw.Layout, "save", side_effect=OSError("disk full")):   # fails part-way through writing
            with self.assertRaises(OSError):
                cw.sync_in_place(plugin_assignments(MS_SAVED, {2: ["315"]}), concert, backups, log=quiet)
        self.assertEqual(filecmp.dircmp(concert, MS_SAVED).diff_files, [])
        self.assertEqual([f for f in os.listdir(self.tmp) if f.startswith(".")], [])
        self.assertFalse(os.path.exists(backups))


class SceneControls(unittest.TestCase):
    """One hidden control mapped in every patch (FOH Remote's Pads controls follow the selected scene)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="concert-scenes-")
        self.src = os.path.join(self.tmp, "Two songs.concert")
        subprocess.run(["/usr/bin/ditto", FIXTURE, self.src], check=True)
        one = os.path.join(self.src, "Concert.patch", "Song One.patch")
        two = os.path.join(self.src, "Concert.patch", "Song Two.patch")
        shutil.copytree(one, two)
        plist = cw.load_plist(os.path.join(two, "data.plist"))
        plist["patch"]["engineNode"]["name"] = "Song Two"
        cw.dump_plist(os.path.join(two, "data.plist"), plist)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def assignments(self, patches=("Song One", "Song Two")):
        row = {"role": "playback.level", "label": "Pads level", "port": "FOH Global", "channel": 1, "cc": 49, "target": "volume",
               "pluginPosition": 0, "pluginName": "Channel strip", "parameterID": "@volume", "parameterName": "Volume",
               "kind": "continuous", "invert": False, "bus": None, "value": None, "shared": True}
        return {"show": "test", "ports": {"FOH Global": {"source": 1695955558, "destination": -1912009415}},
                "strips": [{"key": "scene/%d" % i, "name": name, "mainStage": {"level": "patch", "patchName": name, "stripName": "Lead vox"},
                            "roles": [dict(row)]} for i, name in enumerate(patches)]}

    def write(self, assignments, src, name):
        dst, report = os.path.join(self.tmp, name + ".concert"), {}
        written, skipped = cw.write(assignments, src, dst, log=quiet, report=report)
        return dst, written, skipped, report

    def test_one_control_is_mapped_in_every_scene(self):
        b, written, skipped, _ = self.write(self.assignments(), self.src, "B")
        self.assertEqual(skipped, [])
        self.assertEqual(len(written), 2)
        self.assertEqual(written[0][5], written[1][5], "the same hidden control in both patches")
        ident = written[0][5]
        owners = [name for (uid, ch, cc), (name, _auto) in cw.Layout(b).owners().items() if (uid, ch, cc) == (1695955558, 1, 49)]
        self.assertEqual(owners, [ident], "one control in the layout")
        patches = cw.find_patches(b)
        for name in ("Song One", "Song Two"):
            patch = patches[name]
            m = patch.mapping_of(ident)
            self.assertIsNotNone(m, name)
            _pos, lead = patch.channel("Lead vox")
            self.assertEqual(cw.spec_of(m), ("MABaseplateParameterMapping", 7, None, lead["Channel_instID"], False))
            self.assertIsNotNone(patch.table().index_of(ident), "%s's .cst table has it" % name)

    def test_retired_pads_controls_are_removed(self):
        b, written, _, _ = self.write(self.assignments(), self.src, "B")   # CC 49 on FOH Global ch 1, as the old Pads level
        ident = written[0][5]
        c, again, _, report = self.write({**self.assignments(), "strips": []}, b, "C")
        self.assertEqual([n for _k, n in report["removed"]], [ident])
        self.assertEqual(registrations.registrations(c, ident), set(), "gone from every patch and the layout")

    def test_second_run_keeps_both_and_a_new_scene_joins(self):
        b, written, _, _ = self.write(self.assignments(("Song One",)), self.src, "B")
        ident = written[0][5]
        c, again, _, report = self.write(self.assignments(), b, "C")
        self.assertEqual([(w[0]["key"], w[5]) for w in again], [("scene/1", ident)], "Song Two joins the existing control")
        self.assertEqual(len(report["kept"]), 1)
        _d, third, _s, settled = self.write(self.assignments(), c, "D")
        self.assertEqual((third, len(settled["kept"])), ([], 2))


class FOHMeterInserts(unittest.TestCase):
    """FOH Meter added as the last insert on FX returns, cloned from one MainStage wrote."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="concert-meter-")
        self.src = os.path.join(self.tmp, "Live.concert")
        subprocess.run(["/usr/bin/ditto", MS_SAVED, self.src], check=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def cst(self, bundle, strip):
        return cw.ChannelStripFile(os.path.join(bundle, "Concert.patch", strip + ".cst"))

    def plant_template(self):
        """Stand in for a hand insert: a FOH Meter chunk on Lead vox, made from its last plugin's chunk."""
        lead = self.cst(self.src, "Lead vox")
        donor = max(cw.plugin_chunks(lead), key=cw.plugin_slot)
        h, p = donor[0], bytearray(donor[1])
        p[0x84:0x90] = cw.FOH_METER_CODE
        base = cw.insert_base(cw.csts_in(os.path.dirname(lead.path)))
        cw.add_meter(lead, base, [h, bytes(p)])
        lead.save()

    def assignments(self):
        return {"show": "test", "ports": {}, "strips": [],
                "meters": [{"key": "fx/1", "name": "VRB Return", "mainStage": {"level": "concert", "stripName": "VRB Return"}}]}

    def write(self, src, name):
        dst, report = os.path.join(self.tmp, name + ".concert"), {}
        _w, skipped = cw.write(self.assignments(), src, dst, log=quiet, report=report)
        return dst, skipped, report

    def test_a_fx_return_gets_a_clone_as_its_last_insert(self):
        self.plant_template()
        before = self.cst(self.src, "VRB Return")
        old_ids = {cw.chunk_id(c) for c in before.chunks[1:]}
        b, skipped, report = self.write(self.src, "B")
        self.assertEqual(skipped, [])
        self.assertEqual([m[:2] for m in report["metered"]], [("fx/1", "added")])
        after = self.cst(b, "VRB Return")
        meter = [c for c in cw.plugin_chunks(after) if cw.is_foh_meter(c)]
        self.assertEqual(len(meter), 1)
        slots = sorted(cw.plugin_slot(c) for c in cw.plugin_chunks(before))
        self.assertEqual(cw.plugin_slot(meter[0]), slots[-1] + 1, "the next insert after the last plugin")
        cid = cw.chunk_id(meter[0])
        self.assertNotIn(cid, old_ids)
        self.assertEqual(struct.unpack_from("<I", after.chunks[0][1], 0x84 + 4 * cid)[0], 1, "marked present")
        self.assertEqual(meter[0][1][0x77], report["metered"][0][2])
        # Every other chunk is untouched; the header differs only in that one presence word.
        olds = {cw.chunk_id(c): c for c in before.chunks[1:]}
        for c in after.chunks[1:]:
            if cw.chunk_id(c) != cid:
                self.assertEqual(c[1], olds[cw.chunk_id(c)][1])
        diff = [i for i, (x, y) in enumerate(zip(before.chunks[0][1], after.chunks[0][1])) if x != y]
        self.assertTrue(all(0x84 + 4 * cid <= i < 0x88 + 4 * cid for i in diff), diff)
        self.assertEqual(registrations.registrations(b, MS_LMF), registrations.registrations(self.src, MS_LMF), "mappings untouched")

        _c, _s, again = self.write(b, "C")
        self.assertEqual([m[:2] for m in again["metered"]], [("fx/1", "present")])

    def test_no_meter_to_copy_yet_is_explained(self):
        b, skipped, report = self.write(self.src, "B")
        self.assertEqual(report["metered"], [])
        self.assertEqual([(t["key"], row["role"]) for t, row, _ in skipped], [("fx/1", "fohMeter")])
        self.assertIn("insert it on one strip in MainStage", skipped[0][2])
        self.assertFalse(any(cw.is_foh_meter(c) for c in cw.plugin_chunks(self.cst(b, "VRB Return"))))


class RecordAction(unittest.TestCase):
    """MainStage's Record button as an action on the Master strip (FOH Global ch 1 CC 4)."""

    def test_record_is_action_26_like_master_mute(self):
        row = {"role": "transport.record", "label": "Record", "port": "FOH Global", "channel": 1, "cc": 4, "target": "record",
               "pluginPosition": 0, "pluginName": "Channel strip", "parameterID": "@record", "parameterName": "Record",
               "kind": "toggle", "invert": False, "bus": None, "value": None}
        assignments = {"show": "test", "ports": {"FOH Global": {"source": 1695955558, "destination": -1912009415}},
                       "strips": [{"key": "master/1", "name": "Master", "mainStage": {"level": "concert", "stripName": "Master"}, "roles": [row]}]}
        tmp = tempfile.mkdtemp(prefix="concert-record-")
        try:
            dst = os.path.join(tmp, "Rec.concert")
            written, skipped = cw.write(assignments, MS_SAVED, dst, log=quiet)
            self.assertEqual(skipped, [])
            (_s, _r, cls, param, _slot, ident, _sv), = written
            self.assertEqual((cls, param), ("action", cw.RECORD_ACTION))
            m = cw.Patch(os.path.join(dst, "Concert.patch/data.plist")).mapping_of(ident)
            self.assertEqual(plain(m, strict=True), plain(cw.action_mapping(26), strict=True))
            listed = {r["identity"]: r for r in cw.list_mappings(dst)}[ident]
            self.assertEqual((listed["class"], listed["parameter"], listed["cc"]), ("WsActionParameterMapping", 26, 4))
            hand = registrations.registrations(MS_SAVED, MS_MUTE)
            ours = registrations.registrations(dst, ident)
            self.assertEqual(len(ours), len(hand) + 2, "registered like the hand-made Master Mute, plus Send Value to")
            # Anywhere but the Master strip it's skipped.
            assignments["strips"][0].update(key="out/1", name="Main", mainStage={"level": "concert", "stripName": "Main"})
            _w, skipped = cw.write(assignments, MS_SAVED, os.path.join(tmp, "No.concert"), log=quiet)
            self.assertIn("Master strip", skipped[0][2])
        finally:
            shutil.rmtree(tmp)


class ListMappings(unittest.TestCase):
    """What FOH Bridge reads back to learn from hand-made assignments (phase 5)."""

    def test_reads_written_and_hand_made_controls(self):
        tmp = tempfile.mkdtemp(prefix="concert-list-")
        try:
            dst = os.path.join(tmp, "One.concert")
            written, _ = cw.write(plugin_assignments(MS_SAVED, {2: ["315"]}), MS_SAVED, dst, log=quiet)
            rows = {r["identity"]: r for r in cw.list_mappings(dst)}
            ours = rows[written[0][5]]
            self.assertEqual((ours["source"], ours["channel"], ours["cc"]), (PLUGIN_PORT_UIDS["source"], 1, 1))
            self.assertEqual((ours["class"], ours["parameter"], ours["slot"], ours["position"]), ("MAPlugInParameterMapping", 315, 1, 2))
            self.assertEqual((ours["strip"], ours["level"], ours["patch"]), ("Lead vox", "concert", None))
            self.assertTrue(ours["autogenerated"])
            mute = rows[MS_MUTE]
            self.assertEqual((mute["class"], mute["parameter"]), ("WsActionParameterMapping", 8))
            self.assertNotIn("strip", mute)
            self.assertEqual(rows[MS_LMF]["parameter"], 20)
            json.dumps(list(rows.values()))   # the CLI prints it
        finally:
            shutil.rmtree(tmp)


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="concert-write-")
        self.dst = os.path.join(self.tmp, "Mapped.concert")
        self.assignments = load_json(ASSIGNMENTS)
        self.written, self.skipped = cw.write(self.assignments, FIXTURE, self.dst, log=quiet)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_counts(self):
        by_strip = {}
        for strip, *_ in self.written:
            by_strip[strip["key"]] = by_strip.get(strip["key"], 0) + 1
        # The fixture has no hardware assignments yet, so Lead vox's fader and LMF Gain are written too. At the
        # concert level: Botta Church and Main (fader, mute, solo, pan), and the Master's fader.
        self.assertEqual(by_strip, {"in/1": 48, "in/2": 35, "fx/1": 4, "out/1": 4, "master/1": 2}, "Master: fader and the Master Mute action")
        reasons = {why for _s, _r, why in self.skipped}
        self.assertTrue(any("0x44" in r for r in reasons), "Output 1/2 (kind 0x44) wait for an example")

    def test_every_hidden_control_is_registered_in_the_layout(self):
        tree = decode(load_layout(self.dst))
        hw, proxy = tree["HardwareSetup"], tree["proxyEngineNode"]
        idents = {ident for *_x, ident, _saved in self.written}

        def names(d):
            return [ident_name(k) for k in d["NS.keys"]]

        for label, d in (("inputs", hw["controllerMapping"]), ("outputs", hw["outputControllerAssignment"]),
                         ("settings", hw["globalSettings"]), ("proxy ui", proxy["uiPluginDataDict"]),
                         ("proxy store", proxy["parameterMappingMap"]["storeDict"])):
            self.assertLessEqual(idents, set(names(d)), label)
            self.assertEqual(len(names(d)), len(set(names(d))), label)
        models = tree["OnScreenObjects"]["PluginModels"]["NS.objects"]
        invisible = {ident_name(m["pluginIdentity"]): m for m in models if m.cls == "WsInvisibleScreenControl"}
        self.assertEqual(set(invisible), idents)
        shelves = {id(m.fields.get("shelfUUID")) for m in models}
        self.assertEqual(len(shelves), 1)          # all on the one shared shelf object
        store = proxy["parameterMappingMap"]["storeDict"]
        nulls = {id(v["NS.objects"][0]) for k, v in zip(store["NS.keys"], store["NS.objects"]) if ident_name(k) in idents}
        self.assertEqual(len(nulls), 1)            # one shared null mapping
        for d in (hw["controllerMapping"], hw["globalSettings"], proxy["uiPluginDataDict"], store):
            for k in d["NS.keys"]:
                name = ident_name(k)
                if name in idents:
                    self.assertIs(k, invisible[name]["pluginIdentity"])   # one identity object per control

    def test_every_assignment_is_wired_through(self):
        archive = load_layout(self.dst)
        hw = decode(archive)["HardwareSetup"]
        inputs = {plain(k)["uuidString"]: plain(v) for k, v in zip(hw["controllerMapping"]["NS.keys"], hw["controllerMapping"]["NS.objects"])}
        outputs = {plain(k)["uuidString"]: plain(v) for k, v in zip(hw["outputControllerAssignment"]["NS.keys"], hw["outputControllerAssignment"]["NS.objects"])}
        patch = cw.Patch(os.path.join(self.dst, "Concert.patch/Song One.patch/data.plist"))
        concert = cw.Patch(os.path.join(self.dst, "Concert.patch/data.plist"))
        ports = self.assignments["ports"]
        cst = cw.ChannelStripFile(os.path.join(self.dst, "Concert.patch/Song One.patch/Lead vox.cst"))
        lookup = decode(cst.archive(cst.lookup_id))["dictionary"]
        lookup = dict(zip([plain(k) for k in lookup["NS.keys"]], lookup["NS.objects"]))["IdentityIndexLookup"]
        cst_index = {plain(k)["uuidString"]: plain(v) for k, v in zip(lookup["NS.keys"], lookup["NS.objects"])}
        table = decode(cst.archive(cst.mappings_id))["dictionary"]
        cst_mappings = dict(zip([plain(k) for k in table["NS.keys"]], table["NS.objects"]))
        self.assertEqual(len(cst_index), len(patch.store))
        self.assertEqual(sorted(cst_index.values()), sorted(cst_mappings))
        for strip, row, cls, param, slot, ident, _saved in self.written:
            if strip["mainStage"]["level"] != "patch":
                continue   # concert-level strips: see test_concert_level_strips
            src = inputs[ident]["MIDIPort"]["items"]
            dst = outputs[ident]["MIDIPort"]["items"]
            self.assertEqual((src["uniqueID"], src["isSource"]), (ports[row["port"]]["source"], True))
            self.assertEqual((dst["uniqueID"], dst["isSource"]), (ports[row["port"]]["destination"], False))
            self.assertEqual((inputs[ident]["channelID"], inputs[ident]["controllerID"], inputs[ident]["type"]), (row["channel"], row["cc"], 5))
            key = "\x01IDENTITY:" + ident
            m = decode(plistlib.loads(patch.store[key]))["root"]["NS.objects"][0]
            self.assertEqual(m.cls, {"plugin": "MAPlugInParameterMapping", "bypass": "MABypassParameterMapping",
                                     "baseplate": "MABaseplateParameterMapping"}[cls])
            self.assertEqual(m["parameterIndex_1"].v, param)
            self.assertEqual(m["kGInstIDKey"], 112 if strip["key"] == "in/1" else 116)
            self.assertEqual(m["channelID"]["index"].v, 1 if strip["key"] == "in/1" else 2)
            if cls != "baseplate":
                self.assertEqual(m["slot"].v, slot)
            self.assertIn(key, patch.ui)
            self.assertIn(key, concert.ui)
            self.assertEqual(plain(cst_mappings[cst_index[ident]]), plain(decode(plistlib.loads(patch.store[key]))["root"]), ident)

    def test_concert_level_strips(self):
        concert = cw.Patch(os.path.join(self.dst, "Concert.patch/data.plist"))
        table = cw.MappingTable(cw.ChannelStripFile(os.path.join(self.dst, "Concert.patch/Master.cst")))
        expected = {"fx/1": (100, 8, 0), "out/1": (88, 6, 0), "master/1": (92, 7, 0)}   # inst, MAChannelID type, index
        seen = set()
        for strip, row, cls, param, slot, ident, _saved in self.written:
            if strip["key"] not in expected or cls == "action":
                continue
            seen.add(strip["key"])
            m = decode(plistlib.loads(concert.store["\x01IDENTITY:" + ident]))["root"]["NS.objects"][0]
            inst, ctype, index = expected[strip["key"]]
            self.assertEqual((m["kGInstIDKey"], m["channelID"]["type"].v, m["channelID"]["index"].v), (inst, ctype, index), strip["key"])
            self.assertIn(ident, table.identities(), "concert-level mappings go in the concert's table (Master.cst)")
        self.assertEqual(seen, set(expected))

    def test_specific_targets(self):
        rows = {(s["key"], r["role"]): (cls, param, slot) for s, r, cls, param, slot, *_ in self.written}
        self.assertEqual(rows[("in/1", "band.2.gain")], ("plugin", 20, 2))       # SSL is Lead vox's 3rd plugin
        self.assertEqual(rows[("in/2", "band.2.gain")], ("plugin", 20, 0))       # and Guitar's 1st
        self.assertEqual(rows[("in/1", "mix.fader")], ("baseplate", 7, None))
        self.assertEqual(rows[("in/1", "mix.mute")], ("baseplate", 9, None))
        self.assertEqual(rows[("in/1", "mix.solo")], ("baseplate", 3, None))
        self.assertEqual(rows[("in/1", "mix.pan")], ("baseplate", 10, None))
        self.assertEqual(rows[("in/1", "send.3.level")], ("baseplate", 28, None))  # Rev 1 = Bus 1 = send slot 1
        self.assertEqual(rows[("in/1", "send.3.on")], ("baseplate", 72, None))
        self.assertEqual(rows[("in/1", "ins.1.bypass")], ("bypass", 56, 0))
        self.assertEqual(rows[("in/1", "ins.2.macro.1")], ("plugin", 315, 1))   # Pro-Q 3 Output Level

    def test_nothing_else_changes(self):
        for dirpath, _dirs, files in os.walk(FIXTURE):
            for f in files:
                a = os.path.join(dirpath, f)
                b = os.path.join(self.dst, os.path.relpath(a, FIXTURE))
                if f in ("data.plist", "setupZ.layout"):
                    continue
                if f in ("Lead vox.cst", "Master.cst"):   # the patch's and the concert's mapping tables; every other chunk untouched
                    old_f = cw.ChannelStripFile(a)
                    old_c, new_c = old_f.chunks, cw.ChannelStripFile(b).chunks
                    self.assertEqual(len(old_c), len(new_c))
                    for (oh, op), (nh, np_) in zip(old_c, new_c):
                        cid = int.from_bytes(oh[18:22], "little")
                        if cid in (old_f.mappings_id, old_f.lookup_id):
                            self.assertEqual(oh[:28], nh[:28])
                            self.assertEqual(op[:16], np_[:16])
                        else:
                            self.assertEqual((oh, op), (nh, np_), cid)
                    continue
                self.assertTrue(filecmp.cmp(a, b, shallow=False), b)
        for path in plists(FIXTURE):
            old = cw.Patch(path)
            new = cw.Patch(os.path.join(self.dst, os.path.relpath(path, FIXTURE)))
            for key, blob in old.store.items():
                self.assertEqual(new.store[key], blob, key)
            for key, record in old.ui.items():
                self.assertEqual(new.ui[key], record, key)
            strip = lambda p: {k: v for k, v in p.plist["patch"]["engineNode"].items() if k not in ("parameterMappingMap", "uiPluginDataDict")}
            self.assertEqual(strip(old), strip(new), path)
            self.assertEqual(old.plist.get("channels"), new.plist.get("channels"), path)
        old_layout = decode(load_layout(FIXTURE))
        new_layout = decode(load_layout(self.dst))
        self.assertEqual(plain(old_layout["viewState"]), plain(new_layout["viewState"]))
        old_models = [plain(m) for m in old_layout["OnScreenObjects"]["PluginModels"]["NS.objects"]]
        new_models = [plain(m) for m in new_layout["OnScreenObjects"]["PluginModels"]["NS.objects"]]
        self.assertEqual(new_models[:len(old_models)], old_models)
        self.assertTrue(all(m["_class"] == "WsInvisibleScreenControl" for m in new_models[len(old_models):]))
        old_proxy, new_proxy = old_layout["proxyEngineNode"], new_layout["proxyEngineNode"]
        for key in old_proxy.fields:
            if key not in ("uiPluginDataDict", "parameterMappingMap"):
                self.assertEqual(plain(old_proxy[key]), plain(new_proxy[key]), key)

    def test_second_run_writes_nothing_new(self):
        again = os.path.join(self.tmp, "Again.concert")
        report = {}
        written, _skipped = cw.write(self.assignments, self.dst, again, log=quiet, report=report)
        self.assertEqual(written, [])
        self.assertEqual(len(report["kept"]), len(self.written), "every assignment already there and matching")
        self.assertEqual((report["repointed"], report["removed"]), ([], []))

    def test_refuses_to_overwrite(self):
        with self.assertRaises(SystemExit):
            cw.write(self.assignments, FIXTURE, self.dst, log=quiet)
        with self.assertRaises(SystemExit):
            cw.write(self.assignments, FIXTURE, FIXTURE, log=quiet)

    def test_layout_stays_zlib_packed(self):
        with open(os.path.join(self.dst, "workspace.layout/setupZ.layout"), "rb") as f:
            raw = f.read()
        self.assertEqual(raw[0], 0x78)
        plistlib.loads(zlib.decompress(raw))


if __name__ == "__main__":
    unittest.main(verbosity=2)
