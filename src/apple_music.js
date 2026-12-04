// Run with osascript -l JavaScript. The last argument is JSON, never AppleScript source.
ObjC.import("Foundation");

function run(argv) {
    const action = argv[0], args = JSON.parse(argv[1]);
    const music = Application("Music"), library = music.libraryPlaylists[0];
    function byID(collection, id, repeated) {
        if (!/^[0-9a-f]{16}$/i.test(id)) throw Error("invalid Music persistent ID");
        const items = collection.whose({persistentID: id})();
        if (!items.length || (!repeated && items.length !== 1)) throw Error("Music item unavailable: " + id);
        return items[0];
    }
    function owned(allowMissing) {
        if (!/^[0-9a-f]{32}$/.test(args.token)) throw Error("invalid buffer token");
        const name = "MusicCat Buffer " + args.token;
        const found = music.userPlaylists.whose({name: name})();
        if (!found.length && allowMissing) return null;
        if (found.length !== 1 || found[0].description() !== "MusicCat " + args.token ||
            (args.pid && found[0].persistentID() !== args.pid)) throw Error("buffer identity changed");
        return found[0];
    }
    function sourceTrack(id) {
        if (args.source) {
            try { return byID(byID(music.playlists, args.source).tracks, id, true); }
            catch (_) { /* A track may have left the source since the order was frozen. */ }
        }
        try { return byID(library.tracks, id); }
        catch (error) {
            if (args.pid && args.token) return byID(owned(false).tracks, id);
            throw error;
        }
    }
    function trackStatus(id) {
        const t = sourceTrack(id), p = t.properties();
        let path = null;
        try { path = t.location().toString(); } catch (_) {}
        return {id: p.persistentID, title: p.name, album: p.album, seconds: p.duration,
                kind: p.class, cloud: p.cloudStatus || "", size: p.size || 0, path: path};
    }
    function metadata() {
        let target;
        try { target = byID(library.tracks, args.id); }
        catch (_) { target = music.currentTrack(); }
        const p = target.properties();
        if ((p.persistentID && /^[0-9a-f]{16}$/i.test(args.id) && p.persistentID !== args.id) ||
            p.album !== args.album || p.name !== args.title) return {};
        function tags(row) {
            // Keep Music's scalar and date metadata, including fields added by newer Music versions.
            // A file location is a device-specific reference, not an album tag.
            const values = {};
            for (const [field, value] of Object.entries(row)) {
                if (field === "location" || value === null || value === "") continue;
                if (value instanceof Date) values[field] = value.toISOString();
                else if (["string", "number", "boolean"].includes(typeof value)) values[field] = value;
            }
            return values;
        }
        let peers = [];
        try {
            peers = library.tracks.whose({album: p.album}).properties().filter(row =>
                row.persistentID === p.persistentID ||
                (p.albumArtist ? row.albumArtist === p.albumArtist :
                    (p.compilation ? row.compilation : row.artist === p.artist)));
        } catch (_) {}
        const current = tags(p);
        try { current.artworkCount = target.artworks.length; } catch (_) {}
        return {current: current, libraryTracks: peers.map(tags)};
    }
    // Music sometimes reports artwork but cannot export its bytes for an offline subscription.
    // A package asset ID is a candidate only. Verify the returned recording before using the cover.
    function catalogArtwork(output) {
        let path = (args.path || "").replace(/\/+$/, "");
        if (!path.endsWith(".movpkg")) {
            try { path = sourceTrack(args.id).location().toString().replace(/\/+$/, ""); } catch (_) {}
            if (!path.endsWith(".movpkg")) return null;
        }
        const manifest = $.NSString.stringWithContentsOfFileEncodingError(
            path + "/boot.xml", $.NSUTF8StringEncoding, null);
        if (!manifest || manifest.isNil()) return null;
        const ids = Array.from(new Set(Array.from(ObjC.unwrap(manifest).matchAll(/P[0-9]+_A([0-9]+)_/g), m => m[1])));
        if (ids.length !== 1) return null;
        function fetch(url, limit) {
            const command = $.NSTask.alloc.init, pipe = $.NSPipe.pipe;
            command.launchPath = "/usr/bin/curl";
            command.arguments = ["--silent", "--fail", "--proto", "=https", "--max-time", "4",
                                 "--max-filesize", String(limit), url];
            command.standardOutput = pipe;
            command.standardError = $.NSFileHandle.fileHandleWithNullDevice;
            command.launch;
            const data = pipe.fileHandleForReading.readDataToEndOfFile;
            command.waitUntilExit;
            if (command.terminationStatus !== 0 || !data || !data.length || data.length > limit) return null;
            return data;
        }
        const configured = ObjC.unwrap($.NSProcessInfo.processInfo.environment.objectForKey("MUSICCAT_STOREFRONT"));
        const countries = [configured, ObjC.unwrap($.NSLocale.currentLocale.countryCode), "US", "JP"];
        for (const country of new Set(countries.filter(c => /^[A-Z]{2}$/.test(c)))) {
            const data = fetch("https://itunes.apple.com/lookup?id=" + ids[0] + "&country=" + country, 1024 * 1024);
            if (!data) continue;
            const json = ObjC.unwrap($.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding));
            for (const row of JSON.parse(json).results) {
                if (String(row.trackId) !== ids[0] || row.collectionName !== args.album ||
                    row.trackName !== args.title || (args.disc && row.discNumber !== args.disc) ||
                    (args.track && row.trackNumber !== args.track) ||
                    Math.abs(row.trackTimeMillis / 1000 - args.seconds) > 1.5 ||
                    !/^https:\/\/[a-z0-9.-]+\.mzstatic\.com\//i.test(row.artworkUrl100 || "")) continue;
                const image = fetch(row.artworkUrl100, 4 * 1024 * 1024);
                if (image && image.writeToFileAtomically(output, true)) {
                    return Object.fromEntries(Object.entries(row).filter(([k]) =>
                        !k.toLowerCase().includes("price") && !["currency", "previewUrl"].includes(k)));
                }
            }
        }
        return null;
    }
    function removeDownload() {
        const buffer = owned(false), track = byID(buffer.tracks, args.id);
        if (track.class() === "sharedTrack") return "remote";
        if (!args.path || track.location().toString() !== args.path)
            throw Error("download path changed before removal");
        const se = Application("System Events"), app = se.applicationProcesses.byName("Music");
        music.activate();
        music.reveal(track);
        for (let i = 0; i < 15 && (!app.frontmost() || !app.windows.length); ++i) delay(0.1);
        if (!app.frontmost() || !app.windows.length) throw Error("unlock the Mac and show Music to remove downloads");
        const selection = music.selection();
        if (selection.length !== 1 || selection[0].persistentID() !== args.id ||
            selection[0].location().toString() !== args.path || music.browserWindows[0].view.persistentID() !== args.pid)
            throw Error("Music did not select exactly the requested buffer track");
        const songNames = ["Song", "歌曲", "曲"];
        const removeNames = ["Remove Download", "移除下载", "移除下載項目", "移除下載", "ダウンロードを削除"];
        const bars = app.menuBars[0].menuBarItems().filter(x => songNames.includes(x.name()));
        if (bars.length !== 1) throw Error("cannot identify the Music Song menu");
        const bar = bars[0];
        bar.click();
        try {
            const items = bar.menus[0].menuItems().filter(x => removeNames.includes(x.name()));
            if (items.length !== 1 || !items[0].enabled() || !app.frontmost())
                throw Error("Remove Download is unavailable for this track");
            items[0].click();
        } finally {
            if (bar.selected()) bar.menus[0].actions.byName("AXCancel").perform();
        }
        // Some Music versions ask again. Only the specifically named action is eligible.
        delay(0.25);
        for (const w of app.windows()) {
            for (const sheet of w.sheets()) {
                const confirm = sheet.buttons().filter(b => removeNames.includes(b.name()));
                if (confirm.length === 1 && app.frontmost()) confirm[0].click();
            }
        }
        return "requested";
    }
    let result;
    switch (action) {
        case "source": {
            const lists = music.playlists.whose({name: args.name})().filter(p => p.class() !== "folderPlaylist");
            if (lists.length !== 1) throw Error("expected one playlist named " + args.name + ", found " + lists.length);
            const p = lists[0], ids = p.tracks.persistentID();
            if (!ids.every(id => /^[0-9a-f]{16}$/i.test(id))) throw Error("playlist includes an unresolved library item");
            result = {pid: p.persistentID(), ids: ids}; break;
        }
        case "state": result = music.playerState(); break;
        case "status": result = trackStatus(args.id); break;
        case "metadata": result = metadata(); break;
        case "catalogArtwork": result = catalogArtwork(argv[2]); break;
        case "create": {
            if (owned(true)) throw Error("buffer already exists");
            const p = music.make({new: "userPlaylist", withProperties: {
                name: "MusicCat Buffer " + args.token, description: "MusicCat " + args.token}});
            result = p.persistentID(); break;
        }
        case "members": {
            const p = owned(true);
            result = p ? p.tracks.persistentID() : []; break;
        }
        case "fill": {
            const p = owned(false);
            for (const id of args.ids) music.duplicate(sourceTrack(id), {to: p});
            result = p.tracks.persistentID(); break;
        }
        case "download": {
            const p = owned(false);
            if (args.ids.length === p.tracks.length) music.download(p);
            else for (const id of args.ids) music.download(byID(p.tracks, id));
            result = true; break;
        }
        case "play": {
            if (music.playerState() === "playing") throw Error("Music is already playing");
            music.play(byID(owned(false).tracks, args.id), {once: true}); result = true; break;
        }
        case "stop": {
            const p = owned(true);
            if (p && music.playerState() !== "stopped" && music.currentPlaylist.persistentID() === p.persistentID())
                music.stop();
            result = true; break;
        }
        case "evict": result = removeDownload(); break;
        case "delete": {
            const p = owned(true);
            if (p) music.delete(p);
            if (owned(true)) throw Error("buffer deletion did not finish");
            result = true; break;
        }
        default: throw Error("unknown Music action");
    }
    return JSON.stringify(result);
}
