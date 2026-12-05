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
    function dialogs(app) {
        const result = [];
        for (const window of app.windows()) {
            if (["AXDialog", "AXSystemDialog"].includes(window.subrole())) result.push(window);
            else result.push(...window.sheets());
        }
        return result;
    }
    function downloadFailure() {
        const buffer = owned(false), app = Application("System Events").applicationProcesses.byName("Music");
        const pending = dialogs(app);
        if (pending.length !== 1) return null;
        const dialog = pending[0], buttons = dialog.buttons();
        if (buttons.length !== 1 || !["OK", "好", "確定"].includes(buttons[0].name())) return null;
        const texts = dialog.staticTexts.value().filter(t => typeof t === "string" && t.trim());
        if (!texts.length) return null;
        const templates = ["There was a problem downloading “%”.", "下载“%”时发生了问题。",
                           "下載「%」時發生問題。", "“%”のダウンロード中に問題が起きました。"];
        const matches = name => templates.some(t => texts[0].startsWith(t.replace("%", () => name)));
        const emptyName = args.ids.length === 1 && matches("") && /[（(]8363[）)]/.test(texts[0]);
        const failed = args.ids.filter(id => matches(byID(buffer.tracks, id).name()) || emptyName);
        if (failed.length !== 1) return null;
        // An informational receipt can release a reservation only while that exact track is still remote.
        const status = trackStatus(failed[0]);
        if (status.path || !["sharedTrack", "URLTrack", "urlTrack"].includes(status.kind)) return null;
        if (app.frontmost() && buttons[0].enabled()) buttons[0].click();
        return {id: failed[0], reason: texts.join(" ")};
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
        function checkSelection() {
            const selection = music.selection();
            if (!app.frontmost() || selection.length !== 1 || selection[0].persistentID() !== args.id ||
                selection[0].location().toString() !== args.path || music.browserWindows[0].view.persistentID() !== args.pid)
                throw Error("Music did not select exactly the requested buffer track");
        }
        function blocked(dialog) {
            const message = dialog.staticTexts.value().filter(t => typeof t === "string" && t.trim()).join(" ");
            throw Error("Music download cleanup is blocked by a dialog" + (message ? ": " + message : ""));
        }
        const existing = dialogs(app);
        if (existing.length) blocked(existing[0]);
        checkSelection();
        const songNames = ["Song", "歌曲", "曲"];
        const removeNames = ["Remove Download", "移除下载", "移除下載項目", "移除下載", "ダウンロードしたものを削除", "ダウンロードを削除"];
        const bars = app.menuBars[0].menuBarItems().filter(x => songNames.includes(x.name()));
        if (bars.length !== 1) throw Error("cannot identify the Music Song menu");
        const bar = bars[0];
        bar.click();
        try {
            const items = bar.menus[0].menuItems().filter(x => removeNames.includes(x.name()));
            if (items.length !== 1 || !items[0].enabled() || !app.frontmost())
                throw Error("Remove Download is unavailable for this track");
            items[0].click();
        } catch (error) {
            // NSMenu can still be tracking while AXSelected is false.
            if (app.frontmost() && !dialogs(app).length) se.keyCode(53); // Escape from the menu we just opened.
            throw error;
        }
        // Only handle a confirmation opened by the verified Remove Download command above.
        for (let i = 0; i < 20; ++i) {
            delay(0.15);
            const pending = dialogs(app);
            if (!pending.length) {
                if (!$.NSFileManager.defaultManager.fileExistsAtPath(args.path)) break;
                continue;
            }
            const dialog = pending[0];
            if (pending.length !== 1) blocked(dialog);
            checkSelection();
            const buttons = dialog.buttons();
            let confirm = buttons.filter(b => removeNames.includes(b.name()));
            if (!confirm.length && track.cloudStatus() === "subscription" && /\.(movpkg|m4p)$/i.test(args.path)) {
                // Music can call a newly downloaded subscription asset an "original copy".
                const variants = [
                    ["Do you want to keep your original copy of this song?", "Keep File", "Delete File", "Cancel"],
                    ["你要保留此歌曲的原始副本吗？", "保留文件", "删除文件", "取消"],
                    ["你要保留這首歌的原始副本嗎？", "保留檔案", "刪除檔案", "取消"],
                    ["この曲のオリジナルのコピーを残しますか?", "ファイルを保持", "ファイルを削除", "キャンセル"]
                ];
                const texts = dialog.staticTexts.value(), names = buttons.map(b => b.name());
                const prompt = variants.find(([title, keep, remove, cancel]) => texts.includes(title) &&
                    names.length === 3 && [keep, remove, cancel].every(name => names.includes(name)));
                if (prompt) confirm = buttons.filter(b => b.name() === prompt[2]);
            }
            if (confirm.length !== 1 || !confirm[0].enabled() || !app.frontmost()) blocked(dialog);
            confirm[0].click();
            break;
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
            const members = p.tracks.persistentID();
            const tracks = args.ids.map(id => byID(p.tracks, id));
            if (!tracks.length || new Set(args.ids).size !== tracks.length)
                throw Error("invalid download selection");
            let watchErrors = false;
            try { watchErrors = !dialogs(Application("System Events").applicationProcesses.byName("Music")).length; }
            catch (_) { /* Download state can also be checked without Accessibility. */ }
            if (members.length === tracks.length && members.every((id, i) => id === args.ids[i])) {
                music.download(p);
            } else {
                for (const track of tracks) music.download(track);
            }
            result = {watchErrors: watchErrors}; break;
        }
        case "downloadFailure": result = downloadFailure(); break;
        case "play": {
            if (music.playerState() === "playing") throw Error("Music is already playing");
            music.play(byID(owned(false).tracks, args.id), {once: true}); result = true; break;
        }
        case "stop": {
            const p = owned(true);
            result = true;
            if (!p) break;
            if (args.id) byID(p.tracks, args.id);
            const bufferID = p.persistentID();
            // Music can briefly report "stopped" between a finished track and its first recommendation.
            const until = Date.now() + (args.naturalEnd ? 2200 : 0);
            do {
                if (music.playerState() === "stopped") {
                    if (Date.now() < until) delay(0.15);
                    continue;
                }
                let playingList = null;
                try { playingList = music.currentPlaylist.persistentID(); } catch (_) {}
                if (playingList === bufferID) {
                    music.stop();
                } else if (!playingList && args.id) {
                    try {
                        const current = music.currentTrack(), id = current.persistentID();
                        if (id === args.id) {
                            music.stop();
                        } else if (args.naturalEnd && (!args.successor || args.successor === id) &&
                            /^[0-9a-f]{16}$/i.test(id) && current.class().toLowerCase() === "urltrack" &&
                            music.playerPosition() <= 3) {
                            music.stop();
                            result = "autoplay";
                        } else break;
                    } catch (error) {
                        if (error.errorNumber !== -1728) throw error; // Track disappeared between Apple events.
                    }
                } else break;
                if (Date.now() < until) delay(0.15);
            } while (Date.now() < until);
            break;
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
