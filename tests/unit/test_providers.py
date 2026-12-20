from emailsync.providers import ENDPOINT_PRESETS


def test_endpoint_preset_ids_are_unique_with_required_data():
    for endpoint_type, presets in ENDPOINT_PRESETS.items():
        ids = [preset["id"] for preset in presets]
        assert len(ids) == len(set(ids)), endpoint_type
        assert all(preset.get("label") and preset.get("group") and preset.get("hint") for preset in presets)
        assert all(isinstance(preset.get("fields"), dict) for preset in presets)


def test_all_endpoint_presets_set_insecure_tls_explicitly():
    insecure_presets = []
    for endpoint_type, presets in ENDPOINT_PRESETS.items():
        for preset in presets:
            insecure_tls = preset["fields"]["insecure_tls"]
            assert isinstance(insecure_tls, bool)
            if insecure_tls:
                insecure_presets.append((endpoint_type, preset["id"]))

    assert insecure_presets == [("imap", "proton-bridge")]


def test_imap_presets_have_required_fields_and_verified_hosts():
    for preset in ENDPOINT_PRESETS["imap"]:
        assert {"host", "port", "security"} <= preset["fields"].keys()
        if preset["id"] != "proton-bridge":
            assert preset["fields"]["port"] == 993
            assert preset["fields"]["security"] == "ssl"

    hosts = {preset["id"]: preset["fields"]["host"] for preset in ENDPOINT_PRESETS["imap"]}
    assert hosts == {
        "gmail": "imap.gmail.com",
        "outlook": "outlook.office365.com",
        "icloud": "imap.mail.me.com",
        "yahoo": "imap.mail.yahoo.com",
        "aol": "imap.aol.com",
        "fastmail": "imap.fastmail.com",
        "zoho-personal-com": "imap.zoho.com",
        "zoho-custom-domain-com": "imappro.zoho.com",
        "zoho-personal-eu": "imap.zoho.eu",
        "zoho-custom-domain-eu": "imappro.zoho.eu",
        "zoho-personal-in": "imap.zoho.in",
        "zoho-custom-domain-in": "imappro.zoho.in",
        "zoho-personal-com-au": "imap.zoho.com.au",
        "zoho-custom-domain-com-au": "imappro.zoho.com.au",
        "gmx-net": "imap.gmx.net",
        "gmx-com": "imap.gmx.com",
        "webde": "imap.web.de",
        "proton-bridge": "127.0.0.1",
    }
    zoho_imap = [preset for preset in ENDPOINT_PRESETS["imap"] if preset["id"].startswith("zoho-")]
    assert all(
        preset["hint"] == "Turn on IMAP in Zoho Mail settings, and use the server Zoho shows if it differs"
        for preset in zoho_imap
    )
    proton = next(preset for preset in ENDPOINT_PRESETS["imap"] if preset["id"] == "proton-bridge")
    assert proton["fields"] == {
        "host": "127.0.0.1",
        "port": 1143,
        "security": "starttls",
        "insecure_tls": True,
    }
    assert proton["options"] == {"proton_bridge_layout": True}
    assert proton["hint"] == (
        "Use the Bridge password; in Docker, the container must be able to reach Bridge (see Providers guide)"
    )


def test_url_presets_use_verified_https_urls():
    for endpoint_type in ("jmap", "carddav", "caldav"):
        assert all(
            preset["fields"]["url"].startswith("https://") for preset in ENDPOINT_PRESETS[endpoint_type]
        )

    urls = {
        endpoint_type: {preset["id"]: preset["fields"]["url"] for preset in ENDPOINT_PRESETS[endpoint_type]}
        for endpoint_type in ("jmap", "carddav", "caldav")
    }
    assert urls["jmap"] == {
        "stalwart": "https://mail.example.com",
        "fastmail": "https://api.fastmail.com",
    }
    assert urls["carddav"] == {
        "stalwart": "https://dav.example.com/dav/card/",
        "icloud": "https://contacts.icloud.com/",
        "fastmail": "https://carddav.fastmail.com/",
        "yahoo": "https://carddav.address.yahoo.com/",
        "zoho-com": "https://contacts.zoho.com/",
        "zoho-eu": "https://contacts.zoho.eu/",
        "zoho-in": "https://contacts.zoho.in/",
        "zoho-com-au": "https://contacts.zoho.com.au/",
        "gmx-net": "https://carddav.gmx.net/",
        "gmx-com": "https://carddav.gmx.com/",
        "webde": "https://carddav.web.de/",
    }
    assert urls["caldav"] == {
        "stalwart": "https://dav.example.com/dav/cal/",
        "icloud": "https://caldav.icloud.com/",
        "fastmail": "https://caldav.fastmail.com/",
        "yahoo-aol": "https://caldav.calendar.yahoo.com/",
        "zoho-com": "https://calendar.zoho.com/",
        "zoho-eu": "https://calendar.zoho.eu/",
        "zoho-in": "https://calendar.zoho.in/",
        "zoho-com-au": "https://calendar.zoho.com.au/",
        "gmx-net": "https://caldav.gmx.net/",
        "gmx-com": "https://caldav.gmx.com/",
        "webde": "https://caldav.web.de/",
    }


def test_endpoint_preset_values_do_not_contain_angle_brackets():
    def string_values(value):
        if isinstance(value, dict):
            for nested in value.values():
                yield from string_values(nested)
        elif isinstance(value, list):
            for nested in value:
                yield from string_values(nested)
        elif isinstance(value, str):
            yield value

    assert all("<" not in value for value in string_values(ENDPOINT_PRESETS))
