// Read a room's registered composition. Sample the text's own clock before closing the copy.
(function () {
    var j = DAN_TEXT_JOB, report = new File(j.report);
    function write(file, text) { file.encoding = "UTF-8"; file.open("w"); file.write(text); file.close(); }
    // ExtendScript does not provide JSON in a fresh, headless AE instance.
    function encode(v) {
        if (v === null || v === undefined) return "null";
        if (typeof v === "string") return '"' + v.replace(/["\\\x00-\x1f]/g, function(c) {
            return "\\u" + ("0000" + c.charCodeAt(0).toString(16)).slice(-4);
        }) + '"';
        if (typeof v === "number" || typeof v === "boolean") return String(v);
        var parts = [], i;
        if (v instanceof Array) {
            for (i=0;i<v.length;i++) parts.push(encode(v[i]));
            return "[" + parts.join(",") + "]";
        }
        for (i in v) if (v.hasOwnProperty(i)) parts.push(encode(i) + ":" + encode(v[i]));
        return "{" + parts.join(",") + "}";
    }
    function reject() { throw Error("この合成には映像や未対応の効果があります。元のデザインで文字を編集できます。"); }
    try {
        app.beginSuppressDialogs();
        var project = app.open(new File(j.project)), comp = null;
        for (var i = 1; i <= project.numItems; i++) {
            if (project.item(i) instanceof CompItem && project.item(i).name === j.comp) {comp = project.item(i); break;}
        }
        if (!comp || j.fields.length !== 1 || comp.pixelAspect !== 1) reject();
        var layer = comp.layer(1), group = layer.property("ADBE Text Properties"), look = null;
        // A common isolated emphasis title consists of a text matte, a ramp fill, a stroked
        // duplicate with drop shadow, and a blurred duplicate. Never drop a background or photo.
        if (comp.numLayers === 4) {
            var face = comp.layer(2), edge = comp.layer(3), glow = comp.layer(4);
            var ramp = face.effect(1), shadow = edge.effect(1), blur = glow.effect(1);
            if (!group || face.trackMatteLayer !== layer || face.trackMatteType !== TrackMatteType.ALPHA ||
                face.blendingMode !== BlendingMode.NORMAL || face.effect.numProperties !== 1 ||
                !ramp || ramp.matchName !== "ADBE Ramp" || ramp.property(5).value !== 1 ||
                !shadow || shadow.matchName !== "ADBE Drop Shadow" || edge.effect.numProperties !== 1 ||
                !blur || blur.matchName !== "ADBE Gaussian Blur 2" || glow.effect.numProperties !== 1 ||
                !edge.text || !glow.text || !j.still) reject();
            var ed = edge.text.sourceText.value, gd = glow.text.sourceText.value;
            if (!face.enabled || !edge.enabled || !glow.enabled || face.threeDLayer || edge.threeDLayer ||
                glow.threeDLayer || face.parent || edge.parent || glow.parent || edge.hasTrackMatte || glow.hasTrackMatte ||
                edge.blendingMode !== BlendingMode.NORMAL || glow.blendingMode !== BlendingMode.NORMAL ||
                edge.mask.numProperties || glow.mask.numProperties || face.mask.numProperties) reject();
            if (!ed.applyStroke || !gd.applyStroke || ed.text !== j.fields[0].text || gd.text !== ed.text) reject();
            var rect = layer.sourceRectAtTime(0,false), cy = layer.transform.position.value[1];
            var angle = shadow.property(3).value * Math.PI / 180, dist = shadow.property(4).value;
            look = {colors:[ramp.property(2).value,ramp.property(4).value],
                stop:Math.max(0,Math.min(1,(ramp.property(1).value[1]-cy)/Math.max(1,rect.height)+.5)),
                border:ed.strokeColor,borderWidth:ed.strokeWidth,glow:gd.strokeColor,glowWidth:gd.strokeWidth,
                blur:blur.property(1).value,glowOpacity:glow.transform.opacity.value/100,
                shadow:shadow.property(1).value,shadowOpacity:shadow.property(2).value/255,
                dx:Math.sin(angle)*dist,dy:-Math.cos(angle)*dist,softness:shadow.property(5).value};
        } else if (comp.numLayers !== 1 || !layer.enabled) reject();
        if (!group || layer.threeDLayer || layer.parent || layer.hasTrackMatte ||
            layer.blendingMode !== BlendingMode.NORMAL || layer.property("ADBE Mask Parade").numProperties ||
            layer.property("ADBE Effect Parade").numProperties || group.property("ADBE Text Animators").numProperties) reject();
        var prop = group.property("ADBE Text Document"), doc = prop.value;
        if (prop.isTimeVarying || !doc.pointText || doc.text !== j.fields[0].text || /[\r\n]/.test(doc.text)) reject();
        var tr = layer.transform, fps = comp.frameRate;
        if (comp.duration * fps > 1800) reject();
        var frames = [];
        for (var n = 0; n < Math.ceil(comp.duration * fps - .00001); n++) {
            var t = n / fps, pos = tr.position.valueAtTime(t,false), a = tr.anchorPoint.valueAtTime(t,false);
            var scale = tr.scale.valueAtTime(t,false), rot = tr.rotation.valueAtTime(t,false);
            frames.push([pos[0],pos[1],a[0],a[1],scale[0]/100,scale[1]/100,rot,
                t < layer.inPoint || t >= layer.outPoint ? 0 : tr.opacity.valueAtTime(t,false)/100]);
        }
        // Resolve the actual point-text origin in the composed layer, including RTL justification.
        var bounds = layer.sourceRectAtTime(0, false);
        if (!bounds.width || !/\S/.test(doc.text)) reject();
        var offset = -bounds.left / bounds.width;
        var align = offset < .25 ? "start" : offset > .75 ? "end" : "middle";
        var data = {width:comp.width,height:comp.height,duration:comp.duration,fps:fps,frames:frames,
            look:look,align:align,referenceWidth:bounds.width,referenceText:doc.text,font:doc.font,family:doc.fontFamily || doc.font,face:doc.fontStyle || "",size:doc.fontSize,
            spacing:doc.tracking/1000,fill:doc.applyFill ? doc.fillColor : null,
            stroke:doc.applyStroke ? doc.strokeColor : null,strokeWidth:doc.applyStroke ? doc.strokeWidth : 0,
            strokeOverFill:doc.strokeOverFill};
        write(new File(j.output),encode(data)); write(report,"ok");
    } catch(e) { write(report,e.toString()); }
})();
