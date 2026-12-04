// Discover text in the selected composition and nested compositions by their actual layer IDs.
(function () {
    var job = DAN_TEXT_JOB, project, root, comps = [], seen = {}, fields = [];
    function write(path, text) {
        var file = new File(path); file.encoding = "UTF-8"; file.open("w"); file.write(text); file.close();
    }
    function visit(comp) {
        if (seen[comp.id]) return;
        seen[comp.id] = true;
        var matte = null;
        for (var i = 1; i <= comp.numLayers; i++) {
            var layer = comp.layer(i), group = layer.property("ADBE Text Properties");
            if (group) {
                var prop = group.property("ADBE Text Document");
                if (prop.expressionEnabled) continue; // its value belongs to the driving expression
                for (var key = 0; key < Math.max(1, prop.numKeys); key++) {
                    var index = prop.numKeys ? key + 1 : 0;
                    var value = (index ? prop.keyValue(index) : prop.value).text;
                    if (!value || !/\S/.test(value)) continue;
                    var target = {compId: comp.id, layerId: layer.id, key: index};
                    // Dan's emphasis design uses three copies of one word as matte, outline and glow.
                    if (matte && !index && /^(edge|glow)$/.test(layer.name) && matte.raw === value &&
                        matte.at === layer.inPoint && matte.until === layer.outPoint) {
                        matte.targets.push(target); continue;
                    }
                    var lines = value.replace(/\r\n?/g, "\n").split("\n");
                    var vertical = lines.length > 1;
                    for (var n=0; n<lines.length; n++) if (lines[n].length !== 1) vertical = false;
                    var field = {text: lines.join(vertical ? "" : "\n"), vertical: vertical, raw: value, targets: [target]};
                    if (root === comp) {
                        field.at = index ? Math.max(layer.inPoint, prop.keyTime(index)) : layer.inPoint;
                        field.until = index && index < prop.numKeys ? Math.min(layer.outPoint, prop.keyTime(index+1)) : layer.outPoint;
                    }
                    fields.push(field);
                    matte = !index && /^matte /.test(layer.name) ? field : null;
                }
            } else if (layer.source instanceof CompItem) visit(layer.source);
        }
    }
    try {
        app.beginSuppressDialogs(); project = app.open(new File(job.project));
        for (var j = 1; j <= project.numItems; j++) {
            var c = project.item(j);
            if (!(c instanceof CompItem)) continue;
            comps.push(c);
            if (job.comp && c.name === job.comp) {
                if (root) throw Error("同名のコンポジションが複数あります");
                root = c;
            }
        }
        if (!job.comp) root = project.activeItem instanceof CompItem ? project.activeItem : comps.length === 1 ? comps[0] : null;
        if (!root) throw Error("取り込むコンポジション名を指定してください");
        visit(root);
        if (!fields.length) throw Error("文字を直接編集できるレイヤーがありません");
        project.save(new File(job.snapshot));
        write(job.output, encode({comp:root.name, compId:root.id, duration:root.duration, fields:fields}));
        write(job.report, "ok");
    } catch (e) { write(job.report, e.toString()); }
})();
