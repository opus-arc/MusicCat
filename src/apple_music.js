// Run with osascript -l JavaScript. The last argument is JSON, never AppleScript source.
ObjC.import("Foundation");

function run(argv) {
    const action = argv[0], args = JSON.parse(argv[1]);
    let music;
    try { music = Application("Music"); }
    catch (error) {
        if (error.errorNumber === -2700) throw Error("MCAT_APP_UNAVAILABLE: Music " + error.message);
        throw error;
    }
    const library = music.libraryPlaylists[0];
    const captureVolume = () => ({level: music.soundVolume(), muted: music.mute()});
    function byID(collection, id, repeated) {
        if (!/^[0-9a-f]{16}$/i.test(id)) throw Error("invalid Music persistent ID");
        const items = collection.whose({persistentID: id})();
        if (!items.length || (!repeated && items.length !== 1)) throw Error("Music item unavailable: " + id);
        return items[0];
    }
    function owned(allowMissing) {
        if (args.sourceOnly) throw Error("a source playlist is not a MusicCat playlist");
        if (!/^[0-9a-f]{32}$/.test(args.token)) throw Error("invalid buffer token");
        const name = "MusicCat Buffer " + args.token;
        const found = music.userPlaylists.whose({name: name})();
        if (!found.length && allowMissing) return null;
        if (found.length !== 1 || found[0].description() !== "MusicCat " + args.token ||
            (args.pid && found[0].persistentID() !== args.pid)) throw Error("buffer identity changed");
        return found[0];
    }
    function batchItem(id) {
        if (!args.sourceOnly) {
            const list = owned(false);
            return {list, track: byID(list.tracks, id)};
        }
        if (args.pid !== args.source || !Array.isArray(args.order) || !args.order.includes(id) ||
            !/^[0-9a-f]{16}$/i.test(id)) throw Error("track is outside the saved playlist buffer");
        const list = byID(music.playlists, args.source);
        const tracks = list.tracks.whose({persistentID: id})();
        if (tracks.length) return {list, track: tracks[0]};
        // A user may edit the source after a download was claimed. Keep using its exact library ID.
        return {list: library, track: byID(library.tracks, id)};
    }
    function sourceTrack(id) {
        if (args.source) {
            try { return byID(byID(music.playlists, args.source).tracks, id, true); }
            catch (_) { /* A track may have left the source since the order was frozen. */ }
        }
        try { return byID(library.tracks, id); }
        catch (error) {
            if (args.pid && args.token && !args.sourceOnly) return byID(owned(false).tracks, id);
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
    function musicSharePlayPrompts() {
        const apps = Application("System Events").applicationProcesses;
        const center = apps.byName("UserNotificationCenter"), found = [];
        function scan(windows, labels) {
            for (const window of windows) {
                const text = window.staticTexts.value();
                const row = labels.find(item => text.includes(item[0]));
                if (row) found.push({window, row});
            }
        }
        if (center.exists()) scan(center.windows(), [
            ["SharePlay “Music” content?", "Start Only for Me", "SharePlay", "Cancel"],
            ["同播共享“音乐”内容？", "仅为本人开始", "同播共享", "取消"],
            ["要同播共享「音樂」內容嗎？", "自己開始", "同播共享", "取消"],
            ["要同播同享「音樂」內容嗎？", "只為自己開始", "同播同享", "取消"],
            ["“ミュージック”のコンテンツをSharePlayしますか?", "自分に対してだけ開始", "SharePlay", "キャンセル"]
        ]);
        // For imported music the Music app presents a different, two-button dialog.
        scan(dialogs(apps.byName("Music")), [
            ["Select music from the Apple Music catalog to listen using SharePlay in the Music app.", "Play Only for Me", "Cancel"],
            ["从Apple Music曲库选择音乐以在“音乐”App中使用同播共享进行聆听。", "仅为本人播放", "取消"],
            ["從Apple Music目錄中選擇音樂來在「音樂」App中使用「同播共享」聆聽。", "自己播放", "取消"],
            ["從Apple Music目錄中選擇音樂來在「音樂」App中使用同播同享聆聽。", "只為自己播放", "取消"],
            ["ミュージックアプリでSharePlayを使用して視聴するには、Apple Musicのカタログからミュージックを選択してください。", "自分に対してだけ再生", "キャンセル"]
        ]);
        return found;
    }
    function downloadScope() {
        if (args.token) return owned(false);
        if (!args.source || args.ids.length !== 1) throw Error("a source playlist and one track are required");
        return byID(music.playlists, args.source);
    }
    function downloadFailure() {
        const app = Application("System Events").applicationProcesses.byName("Music");
        const pending = dialogs(app);
        if (pending.length !== 1) return null;
        const dialog = pending[0], buttons = dialog.buttons();
        if (buttons.length !== 1 || !["OK", "好", "確定"].includes(buttons[0].name())) return null;
        const texts = dialog.staticTexts.value().filter(t => typeof t === "string" && t.trim());
        if (!texts.length) return null;
        const templates = ["There was a problem downloading “%”.", "下载“%”时发生了问题。",
                           "下載「%」時發生問題。", "“%”のダウンロード中に問題が起きました。"];
        const message = texts[0].normalize("NFC");
        const matches = name => templates.some(t => message.startsWith(t.replace("%", () => name.normalize("NFC"))));
        const emptyName = args.allowBlank !== false && args.ids.length === 1 && matches("") && /[（(]8363[）)]/.test(texts[0]);
        const buffer = downloadScope();
        const failed = args.ids.filter(id => {
            const track = byID(buffer.tracks, id, true), title = track.name();
            if (emptyName || (title && matches(title))) return true;
            // Music also identifies a failed transfer by the complete title/album/artist label.
            const album = track.album(), artist = track.artist();
            return Boolean(title && album && artist && matches([title, album, artist].join("/")));
        });
        if (failed.length !== 1) return null;
        // An informational receipt can release a reservation only while that exact track is still remote.
        const status = trackStatus(failed[0]);
        if (status.path || !["sharedTrack", "URLTrack", "urlTrack"].includes(status.kind)) return null;
        if (app.frontmost() && buttons[0].enabled()) buttons[0].click();
        return {id: failed[0], reason: texts.join(" ")};
    }
    function cancelStalledDownload() {
        if (!args.source || music.playerState() !== "stopped") return null;
        const list = byID(music.playlists, args.source), track = byID(list.tracks, args.id, true);
        function remote() {
            const t = trackStatus(args.id);
            return t.id === args.id && !t.path && ["sharedTrack", "URLTrack", "urlTrack"].includes(t.kind);
        }
        if (!remote()) return null;
        const title = track.name(), album = track.album(), artist = track.artist();
        if (!title || !album || !artist) return null;
        const label = [title, album, artist].join("/").normalize("NFC"), ids = new Set();
        for (const scope of [list, library]) {
            for (const item of scope.tracks.whose({name: title})()) {
                if (item.album() === album && item.artist() === artist) ids.add(item.persistentID());
            }
        }
        if (ids.size !== 1 || !ids.has(args.id)) return null;
        const app = Application("System Events").applicationProcesses.byName("Music");
        const names = ["Activity", "活动", "活動", "アクティビティ"];
        const activity = () => app.windows().find(w => names.includes(w.name()));
        if (dialogs(app).length) return null;
        const existing = activity();
        if (!existing) {
            const bar = app.menuBars[0].menuBarItems().find(b => ["Window", "窗口", "視窗", "ウインドウ"].includes(b.name()));
            if (!bar) return null;
            const items = bar.menus[0].menuItems().filter(i => names.includes(i.name()) && i.enabled());
            if (items.length !== 1) return null;
            items[0].click();
        }
        const sameLabel = text => typeof text === "string" && text.normalize("NFC") === label;
        const rowMatches = cells => cells.some(c => c.role() === "AXStaticText" && sameLabel(c.value()));
        function matchingRows(win) {
            if (win.scrollAreas.length !== 1) return null;
            const tables = win.scrollAreas[0].tables();
            if (tables.length !== 1) return null;
            // A long-running session can leave hundreds of completed rows. Read their labels in one Apple event.
            const rows = tables[0].rows, texts = rows.uiElements[0].staticTexts.value(), matches = [];
            for (let i = 0; i < texts.length; ++i) {
                if (!texts[i].some(sameLabel)) continue;
                const cells = rows[i].uiElements[0].uiElements();
                if (!rowMatches(cells)) return null;
                matches.push(cells);
            }
            return {matches, count: texts.length};
        }
        const cancel = c => c.role() === "AXButton" && ["Cancel", "取消", "キャンセル"].includes(c.description());
        try {
            for (let i = 0; i < 10 && !activity(); ++i) delay(0.15);
            const win = activity();
            if (!win || win.buttons().some(b => ["Resume Downloads", "继续下载", "恢复下载", "繼續下載", "恢復下載",
                "ダウンロードを再開"].includes(b.name()))) return null;
            const before = matchingRows(win);
            if (!before || before.matches.length !== 1) return null;
            const cells = before.matches[0], buttons = cells.filter(cancel);
            const busy = cells.some(c => c.role() === "AXProgressIndicator" || (c.role() === "AXStaticText" &&
                c.value() && String(c.value()).normalize("NFC") !== label));
            if (busy || buttons.length !== 1 || !buttons[0].enabled() || !remote() ||
                music.playerState() !== "stopped" || dialogs(app).length || !rowMatches(cells)) return null;
            buttons[0].click();
            let clear = 0;
            for (let poll = 0; poll < 12; ++poll) {
                delay(0.25);
                try {
                    const current = activity();
                    if (!current || dialogs(app).length) return null;
                    const after = matchingRows(current);
                    if (!after) { clear = 0; continue; }
                    const stopped = after.matches.length === 1 && !after.matches[0].some(cancel) && after.matches[0].some(c =>
                        c.role() === "AXButton" && ["Resume", "继续", "繼續", "再開"].includes(c.description()));
                    const removed = !after.matches.length && after.count === before.count - 1;
                    clear = removed || stopped ? clear + 1 : 0;
                    if (clear >= 2 && remote()) return {cancelled: args.id};
                } catch (e) {
                    if (![-1719, -1728].includes(e.errorNumber)) throw e;
                    clear = 0; // A disappearing Accessibility element is not a cancellation receipt.
                }
            }
            return null;
        } finally {
            const win = !existing && activity();
            if (win) {
                const close = win.buttons().filter(b => b.subrole() === "AXCloseButton");
                if (close.length === 1) close[0].click();
            }
        }
    }
    function downloadQuality() {
        const se = Application("System Events"), app = se.applicationProcesses.byName("Music");
        const playback = ["Playback", "播放", "再生"];
        const general = ["General", "通用", "一般"];
        function settings() {
            return app.windows().find(w => {
                try {
                    if (!w.toolbars.length || w.subrole() !== "AXDialog") return false;
                    const names = w.toolbars[0].buttons.name();
                    return names.some(n => playback.includes(n)) && names.some(n => general.includes(n));
                } catch (error) {
                    if (![-1719, -1728].includes(error.errorNumber)) throw error;
                    return false; // The preferences window is opening or closing.
                }
            });
        }
        function tier(label) {
            if (/AAC/i.test(label)) return "aac";
            if (/ALAC/i.test(label)) return /192/.test(label) ? "hi-res" : "lossless";
            return null;
        }
        function controls() {
            const win = settings(), group = win.groups[0], items = group.uiElements();
            const check = group.checkboxes().find(b =>
                ["Enable Lossless Audio Checkbox", "Enable Losless Audio Checkbox"].includes(
                    b.attributes.byName("AXIdentifier").value()));
            const buttons = items.filter((b, i) => i && b.role() === "AXPopUpButton" &&
                items[i-1].role() === "AXStaticText" &&
                /^(downloads?|下载|下載|ダウンロード)\s*[:：]?$/i.test(items[i-1].value()) && tier(b.value()));
            if (!check || buttons.length !== 1) throw Error("cannot identify the Music download audio settings");
            return {check: check, button: buttons[0], group: group};
        }
        function value(c) { return {enabled: Boolean(c.check.value()), tier: tier(c.button.value())}; }
        function same(a, b) { return a.enabled === b.enabled && a.tier === b.tier; }
        function busy(reason) { throw Error("MCAT_SETTINGS_BUSY: " + reason); }
        function focus() {
            if (app.frontmost()) return;
            music.activate();
            for (let i=0; i<20 && !app.frontmost(); ++i) delay(0.1);
            if (!app.frontmost()) busy("Music did not come to the foreground");
        }
        function close(names) {
            if (!app.frontmost()) focus();
            const win = settings();
            if (!win || win.sheets.length || dialogs(app).some(w => w.name() !== win.name()))
                busy("Music playback settings are unavailable");
            const buttons = win.groups[0].buttons().filter(b => names.includes(b.name()) && b.enabled());
            if (buttons.length !== 1) busy("cannot close Music playback settings");
            buttons[0].click();
            for (let i=0; i<20 && settings(); ++i) delay(0.1);
            if (settings()) busy("Music playback settings are still open");
        }
        if (settings() || dialogs(app).length) busy("waiting for the existing Music settings or dialog to close");
        focus();
        if (dialogs(app).length) busy("a Music dialog appeared before opening settings");
        se.keystroke(",", {using: "command down"});
        for (let i=0; i<20 && !settings(); ++i) delay(0.1);
        if (!settings()) busy("could not open Music settings");
        let applied = false;
        try {
            const win = settings();
            if (!playback.includes(win.name())) {
                win.toolbars[0].buttons().find(b => playback.includes(b.name())).click();
                delay(0.15);
            }
            delay(0.25);
            let c = controls(), current = value(c);
            if (!args.target || same(current, args.target)) return current;
            if (!args.expected || !same(current, args.expected)) {
                if (args.restore && args.expected) return current;
                throw Error("Music download preference changed");
            }
            const target = args.target;
            if (!["aac","lossless","hi-res"].includes(target.tier) || typeof target.enabled !== "boolean")
                throw Error("invalid Music download quality");
            if (!current.enabled && (target.enabled || current.tier !== target.tier)) {
                c.check.click(); delay(0.2); c = controls();
            }
            if (value(c).tier !== target.tier) {
                c.button.click(); delay(0.12);
                const choices = c.button.menus[0].menuItems().filter(item => tier(item.name()) === target.tier);
                if (choices.length !== 1) throw Error("Music does not offer the requested download quality");
                choices[0].click(); delay(0.18); c = controls();
            }
            if (value(c).enabled !== target.enabled) { c.check.click(); delay(0.12); c = controls(); }
            if (!same(value(c), target)) throw Error("Music did not select the requested download quality");
            close(["OK","好","確定"]); applied = true;
            return target;
        } finally {
            if (!applied && settings() && !settings().sheets.length && !dialogs(app).some(w => w.name() !== settings().name()))
                close(["Cancel","取消","キャンセル"]);
        }
    }
    function dialogText(dialog) {
        return dialog.staticTexts.value().filter(t => typeof t === "string" && t.trim()).join(" ").trim();
    }
    function cleanupDialog() {
        const app = Application("System Events").applicationProcesses.byName("Music");
        const pending = dialogs(app);
        if (!pending.length) return "clear";
        if (pending.length === 1 && app.frontmost()) {
            const dialog = pending[0], buttons = dialog.buttons();
            const notice = "複数のデバイスで音楽を再生しようとしています。" +
                           "ファミリープランでは、最大6人まで同時に音楽をストリーミングできます。";
            if (dialogText(dialog).replace(/\s/g, "") === notice && buttons.length === 1 &&
                ["OK", "好", "確定", "确定"].includes(buttons[0].name()) && buttons[0].enabled())
                buttons[0].click();
        }
        return "waiting"; // Observe the window closing before attempting cleanup again.
    }
    function removeDownload() {
        const {list, track} = batchItem(args.id), selectedListID = list.persistentID();
        if (track.class() === "sharedTrack") return "remote";
        if (!args.path || track.location().toString() !== args.path)
            throw Error("download path changed before removal");
        const se = Application("System Events"), app = se.applicationProcesses.byName("Music");
        function blocked(dialog) {
            let text;
            try { text = dialogText(dialog); }
            catch (error) { if (![-1719, -1728].includes(error.errorNumber)) throw error; }
            throw Error("MCAT_CLEANUP_DIALOG: " + (text || "Music dialog open"));
        }
        function checkDialogs() {
            const pending = dialogs(app);
            if (pending.length) blocked(pending[0]);
        }
        function targetSelected() {
            const selection = music.selection();
            return selection.length === 1 && selection[0].persistentID() === args.id &&
                selection[0].location().toString() === args.path && music.browserWindows[0].view.persistentID() === selectedListID;
        }
        let requested = false;
        function checkSelection() {
            if (!app.frontmost() || !targetSelected()) {
                const prefix = requested ? "" : "MCAT_CLEANUP_FOCUS: ";
                throw Error(prefix + "Music did not select exactly the requested buffer track");
            }
        }
        function revealTrack() {
            checkDialogs();
            music.activate();
            music.reveal(track);
            // Music can return from reveal before the new selection and its playlist view are visible.
            for (let poll = 0; poll < 15; ++poll) {
                if (app.frontmost() && app.windows.length) {
                    checkDialogs();
                    try { if (targetSelected()) return; }
                    catch (error) { if (![-1719, -1728].includes(error.errorNumber)) throw error; }
                }
                delay(0.1);
            }
            if (!app.frontmost() || !app.windows.length) throw Error("unlock the Mac and show Music to remove downloads");
            checkDialogs();
            checkSelection();
        }
        revealTrack();
        const songNames = ["Song", "歌曲", "曲"];
        const removeNames = ["Remove Download", "移除下载", "移除下載項目", "移除下載", "ダウンロードしたものを削除", "ダウンロードを削除"];
        const bars = app.menuBars[0].menuBarItems().filter(x => songNames.includes(x.name()));
        if (bars.length !== 1) throw Error("cannot identify the Music Song menu");
        const bar = bars[0];
        function checkMenu() {
            if (!app.frontmost() || !bar.selected())
                throw Error("MCAT_CLEANUP_FOCUS: Music Song menu changed before removing the download");
        }
        for (let attempt = 0; attempt < 3 && !requested; ++attempt) {
            if (attempt) revealTrack();
            delay(0.2);
            checkDialogs();
            checkSelection();
            bar.click();
            try {
                for (let poll = 0; poll < 4 && app.frontmost(); ++poll) {
                    const items = bar.menus[0].menuItems().filter(x => removeNames.includes(x.name()));
                    if (items.length === 1 && items[0].enabled()) {
                        // Music defers selection Apple events while AppKit is tracking a menu.
                        // Changing the selection in the window dismisses the menu we opened.
                        checkMenu();
                        requested = true; // Never repeat a click whose outcome is uncertain.
                        items[0].click();
                        break;
                    }
                    delay(0.12);
                }
                if (!requested) checkMenu();
            } finally {
                if (!requested && app.frontmost() && bar.selected() && !dialogs(app).length) se.keyCode(53);
            }
        }
        if (!requested) throw Error("Remove Download is unavailable for this track");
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
            checkSelection();
            confirm[0].click();
            break;
        }
        return "requested";
    }
    function autoplay() {
        const se = Application("System Events"), app = se.applicationProcesses.byName("Music");
        if (dialogs(app).length) return null;
        function toggle() {
            for (let attempt = 0; ; ++attempt) {
                try {
                    const matches = [];
                    for (const win of app.windows()) for (const split of win.splitterGroups())
                        for (const group of split.groups()) for (const box of group.checkboxes()) {
                            try {
                                if (box.attributes.byName("AXIdentifier").value() === "autoplay" && box.enabled())
                                    matches.push(box);
                            } catch (_) {}
                        }
                    return matches.length === 1 ? matches[0] : null;
                } catch (error) {
                    if (attempt >= 3 || ![-1719, -1728].includes(error.errorNumber)) throw error;
                    delay(0.15); // The queue pane is replacing its Accessibility elements.
                }
            }
        }
        const show = ["Show Playing Next", "Show Up Next", "显示待播清单", "顯示待播清單", "次に再生を表示"];
        const hide = ["Hide Playing Next", "Hide Up Next", "隐藏待播清单", "隱藏待播清單", "次に再生を非表示"];
        function panel(labels) {
            const menus = app.menuBars[0].menuBarItems().filter(item =>
                ["View", "显示", "顯示", "表示"].includes(item.name()));
            if (menus.length !== 1) return false;
            // Music updates Show/Hide Playing Next when the View menu opens.
            menus[0].click();
            delay(0.12);
            const items = menus[0].menus[0].menuItems;
            const names = items.name().filter(name => labels.includes(name));
            if (names.length === 1 && items.byName(names[0]).enabled()) {
                items.byName(names[0]).click();
                return true;
            }
            if (app.frontmost()) se.keyCode(53);
            return false;
        }
        let opened = false;
        try {
            let box = toggle();
            if (!box) {
                music.activate();
                opened = panel(show);
                if (opened) for (let i = 0; i < 6 && !box; ++i) { delay(0.15); box = toggle(); }
            }
            if (!box) return null;
            function checked() {
                const v = box.value();
                return v === 1 || v === true ? true : v === 0 || v === false ? false : null;
            }
            const value = checked();
            if (typeof args.target !== "boolean" || value !== args.expected || value === args.target) return value;
            box.click();
            for (let i = 0; i < 12 && checked() !== args.target; ++i) delay(0.1);
            return checked();
        } finally {
            if (opened) panel(hide);
        }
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
        case "dismissVolumeNotice": {
            result = false;
            const pending = dialogs(Application("System Events").applicationProcesses.byName("Music"));
            if (pending.length !== 1 || pending[0].subrole() !== "AXDialog") break;
            const notice = pending[0], text = notice.staticTexts.value();
            const known = [
                ["The Music volume is currently turned all the way down.", "To change the volume, drag the slider at the bottom of the Music window."],
                ["“音乐”音量目前已调到最低。", "若要更改音量，请拖移“音乐”窗口底部滑块。"],
                ["「音樂」音量目前已調到最低。", "若要更改音量，請拖移「音樂」視窗底部的滑桿。"],
                ["「音樂」音量目前已調到最低。", "如要更改音量，請拖移「音樂」視窗底部的滑桿。"],
                ["“ミュージック”の音量が最小になっています。", "音量を変更するには、ミュージックウインドウの一番下にあるつまみをドラッグします。"]
            ];
            if (text.length !== 2 || !known.some(([title, detail]) => text[0] === title && text[1] === detail)) break;
            const buttons = notice.buttons();
            if (buttons.length === 1 && ["OK", "好", "確定"].includes(buttons[0].name()) && buttons[0].enabled()) {
                buttons[0].click();
                result = true;
            }
            break;
        }
        case "captureVolume": {
            const previous = captureVolume(), t = args.target, e = args.expected;
            if (t && e && e.level === previous.level && e.muted === previous.muted) {
                if (!Number.isInteger(t.level) || t.level < 0 || t.level > 100 || typeof t.muted !== "boolean")
                    throw Error("invalid Music capture volume");
                if (music.playerState() === "playing") throw Error("Music playback changed before setting capture volume");
                if (previous.level !== t.level) music.soundVolume = t.level;
                if (music.mute() !== t.muted) music.mute = t.muted;
            }
            result = t ? captureVolume() : previous; break;
        }
        case "downloadQuality": result = downloadQuality(); break;
        case "autoplay": result = autoplay(); break;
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
            const p = downloadScope();
            const tracks = args.ids.map(id => byID(p.tracks, id, true));
            if (!tracks.length || new Set(args.ids).size !== tracks.length)
                throw Error("invalid download selection");
            if (tracks.length === 1 && tracks[0].class() === "fileTrack") {
                result = {alreadyLocal: true}; break;
            }
            let watchErrors = false;
            try { watchErrors = !dialogs(Application("System Events").applicationProcesses.byName("Music")).length; }
            catch (_) { /* Download state can also be checked without Accessibility. */ }
            for (const track of tracks) music.download(track);
            result = {watchErrors: watchErrors}; break;
        }
        case "downloadFailure": result = downloadFailure(); break;
        case "cancelStalledDownload": result = cancelStalledDownload(); break;
        case "preparePlayback": {
            if (music.playerState() === "playing") throw Error("Music is already playing");
            batchItem(args.id);
            let before = null;
            try { before = musicSharePlayPrompts(); } catch (_) { /* Accessibility is optional for playback. */ }
            if (before && before.length) throw Error("A Music SharePlay prompt was already open before playback");
            result = {watchSharePlay: before !== null, volume: captureVolume()}; break;
        }
        case "play": {
            if (music.playerState() === "playing") throw Error("Music is already playing");
            music.play(batchItem(args.id).track, {once: true}); result = true; break;
        }
        case "playbackPrompt": {
            if (music.playerState() === "playing") { result = "playing"; break; }
            let prompts;
            try { prompts = musicSharePlayPrompts(); } catch (_) { result = "unavailable"; break; }
            if (!prompts.length) { result = "waiting"; break; }
            if (prompts.length !== 1) throw Error("Ambiguous Music SharePlay prompt");
            const {window, row} = prompts[0], buttons = window.buttons(), names = buttons.map(b => b.name());
            if (names.length !== row.length - 1 || !row.slice(1).every(name => names.includes(name)))
                throw Error("Unrecognized Music SharePlay choices");
            batchItem(args.id);
            const cancel = args.cancel === true;
            const button = buttons.find(b => b.name() === row[cancel ? row.length - 1 : 1]);
            if (!button.enabled()) { result = "waiting"; break; }
            if (music.playerState() === "playing") { result = "playing"; break; }
            button.click(); result = cancel ? "cancelled" : "private"; break;
        }
        case "stop": {
            result = true;
            const id = args.id || (args.sourceOnly && args.playbackID);
            if (args.sourceOnly && (!id || (!args.naturalEnd && music.playerState() === "stopped"))) break;
            const p = args.sourceOnly ? batchItem(id).list : owned(true);
            if (!p) break;
            if (id && !args.sourceOnly) byID(p.tracks, id);
            const bufferID = p.persistentID();
            // Music can briefly report "stopped" between a finished track and its first recommendation.
            const until = Date.now() + (args.naturalEnd ? 5200 : 0);
            let sawStop = args.observedStop === true && args.naturalEnd;
            do {
                if (music.playerState() === "stopped") {
                    sawStop = true;
                    if (Date.now() < until) delay(0.15);
                    continue;
                }
                let playingList = null;
                try { playingList = music.currentPlaylist.persistentID(); } catch (_) {}
                if (playingList === bufferID) {
                    if (args.sourceOnly) {
                        try { if (music.currentTrack().persistentID() !== id) break; }
                        catch (error) { if (error.errorNumber === -1728) break; throw error; }
                    }
                    music.stop();
                } else if (!playingList && id) {
                    try {
                        const current = music.currentTrack(), currentID = current.persistentID();
                        if (currentID === id) {
                            music.stop();
                        } else if (args.naturalEnd && (!args.successor || args.successor === currentID) &&
                            /^[0-9a-f]{16}$/i.test(currentID) && current.class().toLowerCase() === "urltrack" &&
                            (args.successor === currentID || sawStop || args.observedRestart || music.playerPosition() <= 3)) {
                            // AutoPlay can start in the middle of the recommendation. An exact successor
                            // from the worker, or a stopped-to-URL transition observed here, identifies it.
                            // Recheck both the queue and the exact item before stopping it.
                            let playlistID = null;
                            try { playlistID = music.currentPlaylist.persistentID(); } catch (_) {}
                            if (playlistID || music.currentTrack().persistentID() !== currentID) { delay(0.1); continue; }
                            music.stop();
                            result = "autoplay";
                        } else if (!args.naturalEnd) break;
                    } catch (error) {
                        if (error.errorNumber !== -1728) throw error; // Track disappeared between Apple events.
                    }
                } else if (!args.naturalEnd) break;
                if (Date.now() < until) delay(0.15);
            } while (Date.now() < until);
            break;
        }
        case "evict": result = removeDownload(); break;
        case "cleanupDialog":
            try { result = cleanupDialog(); }
            catch (error) {
                if (![-1719, -1728].includes(error.errorNumber)) throw error;
                result = "waiting"; // Accessibility elements can disappear as the dialog closes.
            }
            break;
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
