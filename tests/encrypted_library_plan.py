"""加密库写入与接管请求。所有占位符只在隔离副本内绑定。"""

CREATE, EXPLICIT = "seafile_create_repo", "seafile_create_enc_repo"
CHANGE, UPGRADE = "seafile_change_repo_passwd", "seafile_upgrade_repo_pwd_hash_algorithm"
POST = "seafile_post_file"
SET, IS_SET, GET = "seafile_set_passwd", "seafile_is_passwd_set", "seafile_get_decrypt_key"
POP = ["pop_event", "seaf_server.event"]
PBKDF2 = ("pbkdf2_sha256", "4321")
ARGON = ("argon2id", "2,1024,2")
OWNER = "owner@example.test"
OTHER = "reader@example.test"
MISSING = "00000000-0000-4000-8000-000000000000"
DESC = "加密库等价验证"
VERSIONS = {"legacy": 4, "plain": 0, "v2": 2, "v3": 3, "v4": 4, "explicit": 3}
HASH = {"v3": PBKDF2, "v4": ARGON}
WRITES = {CREATE, EXPLICIT, CHANGE, UPGRADE, POST}


def step(name, request, ret=0, **fields):
    return {"name": name, "request": request, "raw": {"ret": ret}, **fields}


def error(name, request, message, code=503):
    ret = None if request[0] in (CREATE, EXPLICIT, GET) else -1
    if name == "wrong-hash-upgrade":
        ret = 1
    item = step(name, request, ret)
    item["raw"].update(err_code=code, err_msg=message)
    return item


def create(alias):
    rid = "$" + alias
    if alias == "explicit":
        req = [EXPLICIT, rid, alias, DESC, OWNER, "$magic", "$wrapped", "$salt", 3, None, None, None]
    else:
        req = [CREATE, alias, DESC, OWNER, None if alias == "plain" else "$old",
               VERSIONS[alias] or 4, *HASH.get(alias, (None, None))]
    return step("create-" + alias, req, rid, write=alias)


def change(alias):
    return [CHANGE, "$" + alias, "$old", "$new", OWNER]


def upgrade(alias, algo=PBKDF2, pwd="$new"):
    return [UPGRADE, "$" + alias, OWNER, pwd, *algo]


def rejected():
    for prefix, base, fields in (
        ("create", create("v2")["request"], ("name", "desc", "user")),
        ("explicit", create("explicit")["request"], ("id", "name", "desc", "user")),
    ):
        for i, field in enumerate(fields, 1):
            request = base.copy()
            request[i] = None
            yield error(prefix + "-null-" + field, request, "Argument should not be null")
    bad = create("v2")["request"]
    yield error("create-version", [*bad[:5], 1, None, None], "Unsupported encryption version")
    yield error("create-algo", [*bad[:6], "unsupported", "4321"], "Unsupported encryption algothrims")
    for label, index, value, msg in (
        ("id", 1, "invalid", "Invalid repo id"),
        ("duplicate", 1, "$legacy", "Repo already exists"),
        ("version", 8, 5, "Unsupported encryption version"),
        ("magic", 5, "short", "Bad magic"),
        ("key", 6, None, "Bad random key"),
        ("salt", 7, "short", "Bad salt"),
        ("algo", 10, "unsupported", "Unsupported encryption algothrims"),
        ("hash", 10, PBKDF2[0], "Bad pwd_hash"),
    ):
        request = create("explicit")["request"]
        request[index] = value
        yield error("explicit-" + label, request, msg)
    for prefix, base in (("change", change("legacy")), ("upgrade", upgrade("legacy"))):
        for label, value, msg in (("malformed", "invalid", "Invalid repo id"), ("absent", MISSING, "No such library"),
                                  ("plain", "$plain", "Repo not encrypted")):
            yield error(prefix + "-" + label, [base[0], value, *base[2:]], msg)
        for label, index, value, msg in (
            ("null-user", 4 if prefix == "change" else 2, None, "No user given"),
            ("empty", 3, "", "Empty passwd"),
            ("wrong", 2 if prefix == "change" else 3, "$wrong", "Incorrect password"),
        ):
            request = base.copy()
            request[index] = value
            yield error(prefix + "-" + label, request, msg)
    yield error("change-null-old", [CHANGE, "$legacy", None, "$new", OWNER], "Empty passwd")
    for name, algo, params, msg in (
        ("null-algo", None, PBKDF2[1], "Invalid pwd hash algorithm"),
        ("unknown", "unsupported", PBKDF2[1], "Unsupported pwd hash algorithm"),
        ("null-params", PBKDF2[0], None, "Invalid pwd hash params"),
    ):
        yield error("upgrade-" + name, upgrade("legacy", (algo, params)), msg)


def key(label, alias, user=OWNER):
    return step(label + "-key", [GET, "$" + alias, user], kind="key", alias=alias)


def unlock(label, alias, password, user=OWNER):
    return [step(label + "-unlock", [SET, "$" + alias, user, password]), key(label, alias, user)]


def cold(alias):
    return [step(alias + "-cold", [IS_SET, "$" + alias, OWNER]),
            error(alias + "-unavailable", [GET, "$" + alias, OWNER], "Password was not set", 500)]


def view(label, alias):
    return step(label, ["seafile_get_repo", "$" + alias], kind="view", alias=alias)


def write(label, request, alias):
    return [step(label, request, write=alias), step(label + "-event", POP, kind="event", alias=alias),
            step(label + "-drained", POP, None), view(label + "-read", alias)]


def post(leaf):
    request = [POST, "$legacy", "/tmp/first-file-input", "/", leaf, OWNER]
    return write("post-" + leaf, request, "legacy")


def reads(phase):
    result = [step("empty", POP, None)]
    for alias in VERSIONS:
        result.append(view("repo-" + alias, alias))
        if alias == "plain":
            continue
        result += cold(alias)
        password = "$old"
        if alias in ("legacy", "v3"):
            password = "$new"
            result.append(error("retired-" + alias, [SET, "$" + alias, OWNER, "$old"], "Incorrect password", 500))
        result += unlock("reopen-" + alias, alias, password)
    result.append(step("original-file", ["seafile_get_file_id_by_path", "$legacy", "/payload.txt"], "$file"))
    if phase == "after_c_handoff":
        result += post("next.txt")
    if phase == "verify":
        result.append(step("added-file", ["seafile_get_file_id_by_path", "$legacy", "/next.txt"], "$file"))
    return result


def plan():
    setup = [
        step("material", ["generate_magic_and_random_key", 3, "$explicit", "$old"], kind="material"),
        create("plain"), create("legacy"), step("no-create-event", POP, None),
        *unlock("initial", "legacy", "$old"), *post("payload.txt"),
    ]
    steps = [
        *rejected(), step("no-error-event", POP, None),
        *cold("legacy"), *unlock("before", "legacy", "$old"), *unlock("reader", "legacy", "$old", OTHER),
        *write("change-legacy", change("legacy"), "legacy"), key("changed", "legacy"),
        key("reader-still-set", "legacy", OTHER),
        error("old-rejected", [SET, "$legacy", OWNER, "$old"], "Incorrect password", 500),
        *write("upgrade-legacy", upgrade("legacy"), "legacy"), key("upgraded", "legacy"),
        step("unchanged-params", upgrade("legacy", pwd="$wrong")),
        error("wrong-hash-upgrade", upgrade("legacy", ARGON, "$wrong"), "Incorrect password"),
        step("unchanged-no-event", POP, None),
    ]
    for alias in ("v2", "v3", "v4", "explicit"):
        steps += [create(alias), view("created-" + alias, alias), *cold(alias)]
        if alias == "v3":
            steps += [error("wrong-hash-change", [CHANGE, "$v3", "$wrong", "$new", OWNER], "Incorrect password"),
                      *write("change-hash", change(alias), alias), step("still-cold", [IS_SET, "$v3", OWNER]),
                      *unlock("changed-hash", alias, "$new"), *write("upgrade-hash", upgrade(alias, ARGON), alias),
                      key("after-argon", alias)]
        else:
            steps += unlock("check-" + alias, alias, "$old")
    steps.append(step("no-create-event", POP, None))
    return {"c_setup": setup, "steps": steps, **{k: reads(k) for k in ("after_restart", "after_c_handoff", "verify")}}
