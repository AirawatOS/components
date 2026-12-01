#!/usr/bin/env python3
"""Behavioural check — water-complaints finds the PIN code in an address for ANY region of India (not only 1xxxxx),
prefers a PIN the gazetteer knows, and falls back through colony → PIN → ward. Exit 1 on failure."""
import os, sys
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)), "_common"))
import run as wc  # noqa: E402

fails = []
def check(name, ok, detail=""):
    print(("  PASS " if ok else "  FAIL ") + name + (" — " + detail if detail else ""))
    if not ok: fails.append(name)

check("Delhi PIN", wc._pin_of("H.No 12, Kondli, Delhi 110096") == "110096")
check("Bengaluru PIN", wc._pin_of("#45 4th Cross, Jayanagar, Bengaluru - 560041") == "560041")
check("Hyderabad PIN", wc._pin_of("Plot 7, Ameerpet, Hyderabad 500016") == "500016")
check("Chennai PIN with a space", wc._pin_of("12 Anna Salai, Chennai 600 002") == "600002")
check("no PIN", wc._pin_of("Near the water tank, Ward 4") is None)
check("PIN starting with 0 is not a PIN", wc._pin_of("ref 012345") is None)
check("longer number is not a PIN", wc._pin_of("phone 9845012345") is None)
check("last 6-digit number wins when none is known", wc._pin_of("Plot 123456, Jayanagar 560041") == "560041")
wc._GAZ["pincodes"] = {"560011": [77.58, 12.93, "8961892cd8bffff"]}
check("a PIN the gazetteer knows is preferred", wc._pin_of("Plot 560011, Jayanagar 560041") == "560011")
wc._GAZ["localities"] = {"jayanagar": [77.58, 12.92, "8961892cd93ffff"]}
wc._GAZ["wards"] = {"ward 4": [77.6, 12.9, "8961892cdb7ffff"]}
e, method, conf, pin = wc._geocode("Jayanagar", "x 560041", "Ward 4")
check("colony first", method == "colony" and conf == 0.8 and pin == "560041")
e, method, conf, pin = wc._geocode("Unknown colony", "x Bengaluru 560011", "Ward 4")
check("then PIN", method == "pin" and conf == 0.5 and pin == "560011")
e, method, conf, pin = wc._geocode("Unknown colony", "no pin here", "Ward 4")
check("then ward", method == "ward" and conf == 0.3 and pin is None)
print("FAIL" if fails else "ALL PASS"); sys.exit(1 if fails else 0)
