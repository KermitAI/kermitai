import re

GROUPS = ("public", "moderator", "administrator", "guild_owner", "bot_owner")
GROUP_LABELS = ("Public", "Moderator", "Administrator", "Guild Owner", "Bot Owner")
DEFAULT = {
    "version": 1,
    "title": "KermitAI Help",
    "intro": "Choose a category to browse commands.",
    "colour": "#21664F",
    "categories": [
        {"id": "relationships", "label": "💍 Relationships", "pinned": True,
         "cogs": [], "commands": ["marry"]},
        {"id": "economy", "label": "🎁 Economy & Gifts", "pinned": True,
         "cogs": ["Economy"], "commands": ["gift", "bank", "payday"]},
        {"id": "games", "label": "🎮 Games", "pinned": True,
         "cogs": ["Incoherent", "Trivia"], "commands": []},
        {"id": "community", "label": "💬 Community", "pinned": True,
         "cogs": ["Alias", "CustomCommands"], "commands": ["help"]},
    ],
    "overrides": {},
}


def string(value, label, limit, *, empty=False):
    if not isinstance(value, str) or len(value) > limit or (not empty and not value.strip()):
        raise ValueError(f"{label} must be text within {limit} characters.")
    return value


def check_keys(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys():
        raise ValueError(f"Required fields: {', '.join(required)}.")
    if value.keys() - set(required) - set(optional):
        raise ValueError("Unrecognized fields in the menu.")


def validate_layout(layout, label, *, reserved=0, footer_limit=2048):
    fields = layout.get("fields", [])
    if not isinstance(fields, list) or len(fields) > 25:
        raise ValueError(f"{label} fields must be a list of up to 25 entries.")
    total = reserved
    total += len(string(layout.get("title", ""), f"{label} title", 100, empty=True))
    total += len(string(layout.get("intro", ""), f"{label} intro", 700, empty=True))
    total += len(string(layout.get("footer", ""), f"{label} footer", footer_limit, empty=True))
    for index, field in enumerate(fields, 1):
        check_keys(field, ("name", "value"), ("inline",))
        total += len(string(field["name"], f"{label} field {index} name", 256))
        total += len(string(field["value"], f"{label} field {index} value", 1024))
        if type(field.get("inline", False)) is not bool:
            raise ValueError(f"{label} field {index} inline must be true or false.")
    if total > 6000:
        raise ValueError(f"{label} exceeds the embed character budget. Shorten its fields or footer.")


def validate_colour(colour):
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", string(colour, "Colour", 7)):
        raise ValueError("Use a hex colour such as #21664F.")


def validate_categories(categories, *, staff=False):
    if not isinstance(categories, list) or len(categories) > 24:
        raise ValueError("Use up to 24 categories. Other Commands is added automatically.")
    ids = {"other"}
    pinned = 0
    for category in categories:
        optional = ("description", "permission") if staff else ("description",)
        check_keys(category, ("id", "label", "pinned", "cogs", "commands"), optional)
        if staff and category.get("permission", "moderator") not in GROUPS[1:]:
            raise ValueError("Staff category permission must be moderator, administrator, "
                             "guild_owner, or bot_owner.")
        key = string(category["id"], "Category ID", 40)
        if key in ids or not re.fullmatch(r"[a-z0-9_-]+", key):
            raise ValueError("Category IDs must be unique and use lowercase letters, numbers, _ or -.")
        ids.add(key)
        string(category["label"], "Category label", 80)
        string(category.get("description", ""), "Category description", 100, empty=True)
        if type(category["pinned"]) is not bool:
            raise ValueError("Pinned must be true or false.")
        pinned += category["pinned"]
        for field in ("commands", "cogs"):
            if not isinstance(category[field], list):
                raise ValueError(f"{field} must be a list.")
            for entry in category[field]:
                string(entry, field, 150)
    if pinned > 4:
        raise ValueError("Pin up to four categories.")
    pinned_text = sum(
        len(category["label"]) + len(category["description"]) + 8
        for category in categories if category["pinned"] and category.get("description")
    )
    return ids, pinned_text


def validate(menu):
    check_keys(menu, DEFAULT, ("staff", "fields", "footer", "staff_help"))
    if type(menu["version"]) is not int or menu["version"] != 1:
        raise ValueError("Only menu version 1 is supported.")
    string(menu["title"], "Title", 100)
    validate_colour(menu["colour"])
    ids, pinned_text = validate_categories(menu["categories"])
    validate_layout(menu, "Home", reserved=pinned_text)
    if "staff_help" in menu:
        layout = menu["staff_help"]
        keys = ("title", "intro", "fields", "footer")
        check_keys(layout, (), (*keys, "groups", "categories", "colour"))
        if "colour" in layout:
            validate_colour(layout["colour"])
        pinned_text = 0
        if "categories" in layout:
            _, pinned_text = validate_categories(layout["categories"], staff=True)
        validate_layout(layout, "Staff Help", reserved=40 + pinned_text)
        groups = layout.get("groups", {})
        check_keys(groups, (), GROUPS[1:])
        for group, group_layout in groups.items():
            check_keys(group_layout, (), keys)
            validate_layout(group_layout, group, reserved=2600, footer_limit=2000)

    overrides = menu["overrides"]
    if not isinstance(overrides, dict):
        raise ValueError("Overrides must be an object keyed by full command name.")
    for name, entry in overrides.items():
        string(name, "Command", 150)
        check_keys(entry, (), ("group", "hidden", "description", "example", "category"))
        if entry.get("group", "public") not in GROUPS or type(entry.get("hidden", False)) is not bool:
            raise ValueError("Invalid permission group or hidden value.")
        category_id = string(entry.get("category", "other"), "Category ID", 40)
        if category_id not in ids:
            raise ValueError("An override refers to an unknown category.")
        string(entry.get("description", ""), "Description", 800, empty=True)
        string(entry.get("example", ""), "Example", 450, empty=True)
    if "staff" in menu:
        staff = menu["staff"]
        check_keys(staff, (), GROUPS[1:])
        assigned = set()
        for group, names in staff.items():
            if not isinstance(names, list):
                raise ValueError(f"Staff group {group} must be a list of command names.")
            for name in names:
                string(name, "Staff command", 150)
                if name in assigned:
                    raise ValueError("List each staff command only once across all staff groups.")
                assigned.add(name)
    return menu


def export_menu(menu):
    def section(layout):
        return {
            "title": layout.get("title", "Staff Help"),
            "description": layout.get("intro", "Choose a category to browse staff commands."),
            "color": layout.get("colour", menu["colour"]),
            "categories": layout.get("categories", []),
            "fields": layout.get("fields", []),
            "footer": layout.get("footer", ""),
        }

    staff_help = menu.get("staff_help", {})
    staff_section = section(staff_help)
    staff_section["categories"] = [
        {"permission": "moderator", **category} for category in staff_section["categories"]
    ]
    staff_section["groups"] = staff_help.get("groups", {})
    if "staff" in menu:
        staff_section["command_groups"] = menu["staff"]
    return {
        "version": 2,
        "help": section(menu),
        "staff help": staff_section,
        "overrides": menu["overrides"],
    }


def import_menu(data):
    if not isinstance(data, dict) or type(data.get("version")) is not int:
        raise ValueError("The menu must be an object with an integer version.")
    if data["version"] == 1:
        return validate(data)
    if data["version"] != 2:
        raise ValueError("Only menu versions 1 and 2 are supported.")

    check_keys(data, ("version", "help", "staff help", "overrides"))
    required = ("title", "description", "color", "categories", "fields")
    help_section = data["help"]
    staff_section = data["staff help"]
    check_keys(help_section, required, ("footer",))
    check_keys(staff_section, required, ("footer", "groups", "command_groups"))

    def section(layout):
        return {
            "title": layout["title"],
            "intro": layout["description"],
            "colour": layout["color"],
            "categories": layout["categories"],
            "fields": layout["fields"],
            "footer": layout.get("footer", ""),
        }

    menu = {"version": 1, **section(help_section), "overrides": data["overrides"]}
    menu["staff_help"] = {**section(staff_section), "groups": staff_section.get("groups", {})}
    if "command_groups" in staff_section:
        menu["staff"] = staff_section["command_groups"]
    return validate(menu)
