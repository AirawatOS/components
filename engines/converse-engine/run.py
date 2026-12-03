"""ADR-0111 L4 — the CONVERSE ENGINE (aos SDK, kind:engine).

The channel-agnostic conversational GROUNDING, as a governed component. Behaviourally identical to the host's
former `_converse_core`: read the tenant's governed capability index + experience + publications, ground the
model STRICTLY on them (never invent a figure, service, date, or link), and return {reply, citations[],
suggested[]} with every citation validated against a real record. Every public channel calls this one verb, so
the provenance guarantee lives in one certified place. It reasons; it never writes.
"""
import json
from aos import engine, ctx


def _obj(r):
    return r.get("object") if isinstance(r, dict) and "object" in r else r


def _first_obj(s):
    """The reply is strict JSON, but models wander — pull the first {...} block out, tolerate a ```json fence."""
    s = (s or "").strip()
    if s.startswith("```"):
        s = s.strip("`")
        s = s[4:] if s[:4].lower() == "json" else s
    i, j = s.find("{"), s.rfind("}")
    try:
        return json.loads(s[i:j + 1]) if i >= 0 and j > i else {}
    except Exception:
        return {}


LANG = {"en": "English", "ar": "Arabic", "hi": "Hindi"}                 # 0.4.1: Arabic


@engine.verb("converse", implements="platform.converse@0.1.0")
def converse(body):
    """Answer a public question grounded ONLY in the tenant's governed capabilities/experience/publications."""
    tenant = ctx.tenant
    text = str(body.get("text") or body.get("question") or "")[:600]
    locale = body.get("locale") or "en"
    base = str(body.get("base") or "").rstrip("/")
    # 0.2.0 (ADR-0155): the last few turns, so a follow-up keeps its subject
    history = []
    for h in (body.get("history") or [])[-6:]:
        if isinstance(h, dict) and h.get("role") in ("user", "assistant") and str(h.get("text") or "").strip():
            history.append({"role": h["role"], "content": str(h["text"])[:500]})

    def mine(schema, lim=200):
        out = []
        try:
            for r in ctx.facts(schema).list():
                o = _obj(r)
                if str(o.get("id", "")).split(":")[1:2] == [tenant]:   # the tenant's OWN records only
                    out.append(o)
        except Exception:
            pass
        return out[:lim]

    prof = (mine("platform.agency_profile", 5) or [{}])[0]
    caps = mine("platform.capability")
    pubs = mine("platform.publication")
    # LIVE service offerings (ADR-0067) — passed in the body by the host (network-side, not registry facts). These
    # are the real services a citizen can apply for; without them the bot only knows the capability index.
    offs = [o for o in (body.get("offerings") or []) if isinstance(o, dict) and o.get("service_id")]
    name = prof.get("display_name") or (tenant[:1].upper() + tenant[1:])
    # 0.4.1 (ADR-0159): passages from the organisation's documents that THIS person may read (the host applies the
    # audience rules and passes only passages that answer the question — the Answer band)
    docs = [d for d in (body.get("knowledge") or []) if isinstance(d, dict) and d.get("ref") and d.get("text")][:6]
    if not caps and not pubs and not offs and not docs and body.get("knowledge_searched"):
        # 0.4.2: the organisation's documents were searched for this person, and none they may read answers it
        ar = locale == "ar"
        msg = ("لم أجد إجابة عن هذا السؤال في الوثائق المتاحة لك." if ar else
               "I couldn't find this in the documents available to you.")
        if not body.get("signed_in"):
            msg += (" إذا كنت عضواً، سجّل الدخول لترى المزيد." if ar else " If you are a member, sign in to see more.")
        return {"reply": msg, "citations": [], "suggested": [], "agency": prof.get("legal_name") or name}
    if not caps and not pubs and not offs and not docs:
        return {"reply": f"{name} has not published any public services yet.", "citations": [], "suggested": [],
                "agency": prof.get("legal_name") or name}

    def open_url(c):
        return (base + "/run?app=" + c.get("target_ref")) if (base and c.get("target_kind") == "app" and c.get("target_ref")) else None

    def svc_url(o):
        if o.get("apply_url"):                                          # 0.2.0: the host knows where it is applied for
            return o["apply_url"]
        return (base + "/run?app=jan-seva&service=" + (o.get("service_id") or "")) if base else None

    agency = prof.get("legal_name") or name
    mat = {"agency": agency, "jurisdiction": prof.get("jurisdiction") or "", "mandate": prof.get("mandate") or "",
           "services": [dict({"ref": o.get("id"), "title": o.get("title"), "domain": o.get("domain"),
                              "summary": o.get("description"), "apply_url": svc_url(o)},
                             **({"details": o["details"]} if isinstance(o.get("details"), dict) else {})) for o in offs],
           "capabilities": [{"ref": c.get("id"), "title": c.get("title"), "type": c.get("type"),
                             "summary": c.get("summary"), "topics": c.get("topics"), "open_url": open_url(c)} for c in caps],
           "notices": [{"ref": p.get("id"), "title": p.get("title"), "summary": p.get("summary"),
                        "status": p.get("status"), "effective_from": p.get("effective_from")} for p in pubs]}
    # 0.4.0 (ADR-0155 stage 3): a signed-in member's OWN applications, passed by the host - never anyone else's
    if docs:
        mat["documents"] = [{"ref": d["ref"], "title": d.get("title"), "excerpt": str(d["text"])[:900]} for d in docs]
    mine_apps = body.get("your_applications")
    if isinstance(mine_apps, list):
        mat["your_applications"] = mine_apps[:20]
    sysp = (
        f"You are the public assistant for {agency} ({mat['jurisdiction']}). Answer the person's question "
        "USING ONLY the AGENCY MATERIAL provided (services = things a person can apply for, each with an apply_url and, "
        "where given, `details`: the questions the form asks, the documents needed and when, the steps with the time "
        "allowed in days, and the fee rules; capabilities = datasets/maps/tools; notices = public announcements; documents = excerpts from the organisation's "
        "own policies and regulations that this person may read). When a document excerpt answers the question, answer "
        "from it, keep its numbers exactly, and name the document and clause number (e.g. 'Student Handbook, 3.1'). "
        "When asked how to apply, give the steps and the apply_url. When asked about documents, list them from details, "
        "saying which are needed only after a certain answer. When asked about a fee, work it out ONLY from the fee "
        "rules and show how; if it needs a fact the person has not given (area, land use, value), say which; if there "
        "are no fee rules, say the service lists no fee. When asked how long, use the steps' time allowed. Do NOT "
        "invent services, figures, dates, documents or links. If the material does not answer it, say so plainly and "
        "point to what IS available. You cannot submit an application or see anyone's application: say so if asked, "
        "and point to the apply_url. Never ask for Aadhaar, phone numbers or other personal identifiers; if the person "
        "types one, do not repeat it and remind them not to share it here. Use the conversation so far for follow-ups. "
        "If the material has `your_applications`, the person is signed in and these are THEIR OWN applications: answer "
        "questions about their applications from it (where each one is, the step it is at and the time that step allows, "
        "how long since it was sent, the outcome); never mention anyone else's. If it has none, say they have no "
        "applications on this website. If `your_applications` is absent, the person is not signed in: tell them to sign "
        "in to see their applications. For a question the material cannot answer, suggest 'Ask the office'. "
        "Be concise (2-5 sentences, or a short list). "
        f"Write in the language of the person's question; if unclear, in {LANG.get(locale, 'English')}. "
        'Return ONLY strict JSON: {"reply": string, "used": [refs you relied on], '
        '"suggested": [up to 3 short follow-up questions the material can answer]}.')
    msgs = [{"role": "system", "content": sysp},
            {"role": "system", "content": "AGENCY MATERIAL:\n" + json.dumps(mat, ensure_ascii=False)}]
    msgs += history                                                        # 0.2.0: the conversation so far
    msgs.append({"role": "user", "content": "QUESTION: " + text})
    raw = ctx.ai(msgs, max_tokens=800)
    out = _first_obj(raw)
    reply = (out.get("reply") or "").strip() or "I don't have that information yet."
    by_ref = {c.get("id"): ("capability", c) for c in caps}
    by_ref.update({p.get("id"): ("publication", p) for p in pubs})
    by_ref.update({o.get("id"): ("service", o) for o in offs})
    by_ref.update({d["ref"]: ("document", d) for d in docs})            # 0.4.1
    cites = []
    for ref in (out.get("used") or [])[:6]:
        kc = by_ref.get(ref)
        if not kc:
            continue                                                   # VALIDATE: drop any ref the model invented
        kind, rec = kc
        prov = rec.get("provenance_contract") if isinstance(rec.get("provenance_contract"), str) else None
        url = open_url(rec) if kind == "capability" else (svc_url(rec) if kind == "service" else None)
        cites.append({"ref": ref, "kind": kind, "title": rec.get("title"),
                      "open_url": url,
                      "provenance": prov or rec.get("source") or ("governed " + kind)})
    sugg = [s for s in (out.get("suggested") or []) if isinstance(s, str)][:3]
    return {"reply": reply, "citations": cites, "suggested": sugg, "agency": agency}


@engine.verb("draft", implements="platform.converse@0.1.0")
def draft(body):
    """0.3.0 (ADR-0155 stage 2): propose answers to an application form from the person's own words.
    It only PROPOSES: the person reviews every answer and presses Submit themselves. It never invents an answer
    the words do not support, and never fills identity fields (the host leaves them out)."""
    qs = [q for q in (body.get("questions") or []) if isinstance(q, dict) and q.get("key")][:60]
    text = str(body.get("text") or "")[:1500]
    current = {k: v for k, v in (body.get("answers") or {}).items() if isinstance(k, str)}
    locale = body.get("locale") or "en"
    if not qs or not text.strip():
        return {"answers": {}, "unsure": [], "ask": []}
    sysp = ("You help a person fill in an application form. From THEIR OWN WORDS ONLY, propose answers to the form's "
            "questions. Rules: answer a question only if the words clearly support it - never guess or invent; for a "
            "question with choices, answer with one of the choice `value`s exactly; numbers as plain numbers (no units); "
            "dates as YYYY-MM-DD; keep the person's wording for free-text answers (fix only obvious typos); do not "
            "answer questions about the person's identity; leave out anything already answered in CURRENT ANSWERS "
            "unless the words clearly change it; never derive one answer from another (a house or door number is not a plot or "
            "survey number; a purchase year is not a deed date). List in `unsure` the keys you could not answer from the words, and in "
            "`ask` up to 3 short questions to ask the person next (in "
            + ("Hindi" if locale == "hi" else "English") + "). "
            'Return ONLY strict JSON: {"answers": {key: value}, "unsure": [keys], "ask": [questions]}.')
    raw = ctx.ai([{"role": "system", "content": sysp},
                  {"role": "user", "content": "FORM QUESTIONS:\n" + json.dumps(qs, ensure_ascii=False)
                   + "\n\nCURRENT ANSWERS:\n" + json.dumps(current, ensure_ascii=False)
                   + "\n\nTHE PERSON'S WORDS:\n" + text}], max_tokens=2000)   # a reasoning model spends tokens thinking first
    out = _first_obj(raw)
    keys = {q["key"] for q in qs}
    ans = {k: v for k, v in (out.get("answers") or {}).items() if k in keys and v not in (None, "")}
    return {"answers": ans, "unsure": [k for k in (out.get("unsure") or []) if k in keys][:30],
            "ask": [x for x in (out.get("ask") or []) if isinstance(x, str)][:3]}


HANDLERS = engine.handlers()
