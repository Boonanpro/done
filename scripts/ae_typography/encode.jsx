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
