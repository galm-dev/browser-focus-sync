"""Protocol 2 keeps tabs whose URL only the origin machine can open on that machine."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import coordinator as c
import linux_control as lc
import mac_agent as m
import structure as s
import structure_records as sr

LOCAL_URL = "file:///home/user/report.pdf"


def write_session(profile: Path, data: dict) -> None:
    import lz4.block
    (profile / "zen-sessions.jsonlz4").write_bytes(b"mozLz40\0" + lz4.block.compress(json.dumps(data).encode()))


def run_node(code: str) -> dict:
    result = subprocess.run(["node", "-e", code], capture_output=True, text=True)
    if result.returncode != 0:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


class LocalOnlyInventory(unittest.TestCase):
    def test_protocol_two_inventory_leaves_out_local_only_urls_and_legacy_keeps_them(self):
        data = {"tabs": [
            {"zenSyncId": "page", "entries": [{"url": "https://page.invalid/"}]},
            {"zenSyncId": "file", "entries": [{"url": LOCAL_URL}]},
            {"zenSyncId": "upper", "entries": [{"url": "FILE:///C:/notes.txt"}]},
            {"zenSyncId": "extension", "entries": [{"url": "moz-extension://0a1b/options.html"}]},
            {"zenSyncId": "blob", "entries": [{"url": "blob:https://page.invalid/0a1b"}]},
            {"zenSyncId": "pinned-file", "pinned": True, "entries": [{"url": "about:blank"}],
             "_zenPinnedInitialState": {"entry": {"url": LOCAL_URL}}},
        ]}
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory)
            write_session(profile, data)
            with patch.object(c.cfg, "MULTIPARTICIPANT", True):
                self.assertEqual(lc.stored_tab_ids(profile), {"page"})
                self.assertEqual(m.tab_ids(profile), {"page"})
            with patch.object(c.cfg, "MULTIPARTICIPANT", False):
                self.assertEqual(len(lc.stored_tab_ids(profile)), 6)

    def test_summary_names_locally_kept_closures(self):
        self.assertEqual(s.summary({"ok": True, "requested": 0, "keptLocal": ["file"]}),
                         "ok=True requested=0 keptLocal=file")


@unittest.skipUnless(shutil.which("node"), "node unavailable")
class LocalOnlyProjection(unittest.TestCase):
    PREFIX = """
// As Zen projects them: the split's tabs appear in the Space only through the split.
const records=new Map([
 ["s",{kind:"space",data:{children:["split","loose","other"]}}],
 ["page",{kind:"tab",data:{tabId:"page",url:"https://page.invalid/",pinned:true}}],
 ["file",{kind:"tab",data:{tabId:"file",url:"%s",pinned:true}}],
 ["loose",{kind:"tab",data:{tabId:"loose",url:"%s",pinned:true}}],
 ["other",{kind:"tab",data:{tabId:"other",url:"https://other.invalid/",pinned:true}}],
 ["split",{kind:"split",data:{splitId:"split",tabs:["page","file"]}}],
 ["zen-layout",{kind:"layout",data:{spaces:["s"],essentials:{default:["page","file"],work:["file"]}}}]]);
const model={projections:()=>records,projectRecord:id=>records.get(id)};
const ChromeUtils={importESModule:path=>path.includes("ZenSpacesSyncModel")?{ZenSpacesSyncModel:model,recordDigest:(kind,data)=>JSON.stringify([kind,data])}:path.includes("ZenSessionManager")?{ZenSessionStore:{}}:{SessionSaver:{}}};
const Services={wm:{getMostRecentWindow:()=>({})}};
""" % (LOCAL_URL, LOCAL_URL)

    def test_protocol_two_neither_digests_exports_nor_orders_local_only_tabs(self):
        body = """
return {digested:Object.keys(digests()).sort(),exported:exportRecord("file")!==null,
        split:exportRecord("split")!==null,children:exportRecord("s").cleartext.data.children,
        essentials:exportRecord("zen-layout").cleartext.data.essentials};
"""
        code = self.PREFIX + "const f=new Function(" + json.dumps(sr.PRELUDE + body) + \
            ");console.log(JSON.stringify({legacy:f(false,()=>{}),multi:f(true,()=>{})}));"
        result = run_node(code)
        self.assertEqual(result["multi"], {
            "digested": ["other", "page", "s", "zen-layout"], "exported": False, "split": False,
            "children": ["page", "other"], "essentials": {"default": ["page"]}})
        self.assertEqual(result["legacy"], {
            "digested": ["file", "loose", "other", "page", "s", "split", "zen-layout"], "exported": True,
            "split": True, "children": ["split", "loose", "other"],
            "essentials": {"default": ["page", "file"], "work": ["file"]}})

    def test_live_inventory_leaves_out_local_only_tabs(self):
        import sync_now
        self.assertIn("sharedTabIds(ZenSpacesSyncModel.projections())", Path(sync_now.__file__).read_text())
        code = s.LOCAL_ONLY_JS + """
const projections=new Map([["page",{kind:"tab",data:{url:"https://page.invalid/"}}],
 ["file",{kind:"tab",data:{url:"%s"}}],["folder",{kind:"folder",data:{}}]]);
console.log(JSON.stringify(sharedTabIds(projections)));
""" % LOCAL_URL
        self.assertEqual(run_node(code), ["page"])


@unittest.skipUnless(shutil.which("node"), "node unavailable")
class LocalOnlyClosure(unittest.TestCase):
    """A closure decided elsewhere leaves this machine's local-only tab open."""

    def apply(self, multiparticipant: bool, payload: dict | None = None) -> dict:
        prefix = """
const records=new Map([
 ["page",{kind:"tab",data:{tabId:"page",url:"https://page.invalid/"}}],
 ["file",{kind:"tab",data:{tabId:"file",url:"%s"}}]]);
const present=new Set(records.keys());
const batches=[];
const model={projections:()=>new Map([...records].filter(([id])=>present.has(id))),
  projectRecord:id=>present.has(id)?records.get(id):null,invalidate:()=>{}};
const applier={applyBatch:async batch=>{batches.push(batch);
  for(const r of batch){if(r.deleted)present.delete(r.id);else{present.add(r.id);records.set(r.id,{kind:"tab",data:r.cleartext.data});}}
  return [];}};
const store={getSidebarData:()=>({tabs:[...present].map(id=>({zenSyncId:id}))})};
const win={gZenWorkspaces:{promiseInitialized:Promise.resolve(),getWorkspaces:()=>[]},
  gBrowser:{tabs:[]},setTimeout:(f,ms)=>setTimeout(f,ms),
  document:{getElementById:id=>present.has(id)?{id}:null}};
const ChromeUtils={importESModule:path=>path.includes("ZenSpacesSyncModel")?{ZenSpacesSyncModel:model,recordDigest:(kind,data)=>JSON.stringify([kind,data])}
  :path.includes("ZenSessionManager")?{ZenSessionStore:store}
  :path.includes("ZenSpacesSyncApplier")?{ZenSpacesSyncApplier:applier}:{SessionSaver:{run:async()=>{}}}};
const Services={prefs:{getBoolPref:()=>false},wm:{getMostRecentWindow:()=>win}};
""" % LOCAL_URL
        body = """
new Function(%s)(%s,%s,report=>{
  console.log(JSON.stringify({report:{ok:report.ok,keptLocal:report.keptLocal,remaining:report.remaining,
    missing:report.missing},tombstones:batches[0].filter(r=>r.deleted).map(r=>r.id),
    applied:batches[0].filter(r=>!r.deleted).map(r=>r.id),open:[...present].sort(),
    fileUrl:records.get("file").data.url}));
});
""" % (json.dumps(sr.APPLY), json.dumps(payload or {"closingTabIds": ["page", "file"]}),
       "true" if multiparticipant else "false")
        return run_node(prefix + body)

    def test_protocol_two_keeps_the_local_only_tab_and_closes_the_shared_one(self):
        result = self.apply(True)
        self.assertEqual(result["tombstones"], ["page"])
        self.assertEqual(result["open"], ["file"])
        self.assertEqual(result["report"], {"ok": True, "keptLocal": ["file"], "remaining": [], "missing": []})

    def test_legacy_closes_both(self):
        result = self.apply(False)
        self.assertEqual(result["tombstones"], ["page", "file"])
        self.assertEqual(result["open"], [])
        self.assertEqual(result["report"], {"ok": True, "keptLocal": [], "remaining": [], "missing": []})

    @staticmethod
    def tab(tab_id: str, url: str, op: str | None = None) -> dict:
        record = {"id": tab_id, "cleartext": {"id": tab_id, "kind": "tab", "data": {"tabId": tab_id, "url": url}}}
        return dict(record, op=op) if op else record

    def test_protocol_two_neither_replaces_a_local_only_tab_nor_creates_one(self):
        # A stranded copy navigated elsewhere, an older peer's file:// tab, and an ordinary new page.
        payload = {"tabRecords": [self.tab("file", "https://elsewhere.invalid/"), self.tab("new-file", LOCAL_URL),
                                  self.tab("new-page", "https://new.invalid/")],
                   "records": [self.tab("file", "https://elsewhere.invalid/", "update")]}
        result = self.apply(True, payload)
        self.assertEqual(result["applied"], ["new-page"])
        self.assertEqual(result["fileUrl"], LOCAL_URL)
        self.assertEqual(result["open"], ["file", "new-page", "page"])
        self.assertEqual(result["report"], {"ok": True, "keptLocal": ["file", "new-file", "file"],
                                            "remaining": [], "missing": []})

    def test_legacy_applies_incoming_records_as_before(self):
        payload = {"tabRecords": [self.tab("new-file", LOCAL_URL)], "records": [self.tab("file", "https://x.invalid/", "update")]}
        result = self.apply(False, payload)
        self.assertEqual(result["applied"], ["new-file", "file"])
        self.assertEqual(result["report"]["keptLocal"], [])


if __name__ == "__main__":
    unittest.main()
