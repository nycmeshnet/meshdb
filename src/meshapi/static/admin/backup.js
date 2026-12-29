(() => {
    const code = document.querySelector(".backup-code[data-model]");
    if (!code || !window.hljs) return;

    const languages = new Map([
        ["routeros", "routeros"], ["junos", "junos"],
        ["ios", "cisco"], ["iosxr", "cisco"], ["nxos", "cisco"],
        ["airos", "properties"], ["airos10", "properties"], ["airfiber", "properties"],
    ]);
    const language = languages.get(code.dataset.model.toLowerCase());
    if (!language) return;

    // Saved configurations, including both hierarchical and "set" Junos exports.
    const values = [
        hljs.QUOTE_STRING_MODE,
        { scope: "number", match: /\b\d+(?:\.\d+){0,3}(?:\/\d+)?\b/ },
    ];
    hljs.registerLanguage("junos", () => ({
        keywords: {
            $pattern: /[\w-]+/,
            keyword: "set delete deactivate activate interfaces unit family inet inet6 address system host-name " +
                "description vlan-id protocols bgp ospf neighbor group peer-as routing-options policy-options",
        },
        contains: [
            hljs.HASH_COMMENT_MODE, hljs.C_BLOCK_COMMENT_MODE,
            { scope: "title", match: /[\w.-]+(?=\s*\{)/ },
            { scope: "built_in", match: /\b[a-z]+-\d+\/\d+\/\d+(?:\.\d+)?/ },
            ...values,
        ],
    }));
    hljs.registerLanguage("cisco", () => ({
        case_insensitive: true,
        keywords: "interface router ip ipv6 address description vlan switchport access trunk mode network " +
            "ospf bgp neighbor route hostname no shutdown enable vrf feature line transport",
        contains: [
            hljs.COMMENT("!", "$"),
            { scope: "built_in", match: /\b(?:[a-z]*Ethernet|Loopback|Port-channel|Vlan)\d[\d/.]*/i },
            ...values,
        ],
    }));

    // Highlight each row independently so line numbers and whitespace stay intact.
    for (const row of code.children) {
        const text = row.textContent;
        if (text && text.length <= 8192) {
            row.innerHTML = hljs.highlight(text, { language }).value;
        }
    }
})();
