"""
The fourth slot: a leased virtual JavaCard on the LAN, reached from the page's
own WebSocket, driven by the wallet's unmodified pysatochip.

Everything above the transport is the wallet's: pysatochip finds the card,
reads its identity, selects the applet and asks for its status, and the lines it
logs are the oracle here, as in test_cards_browser.py. What is under the
transport is not ours: card_service -> CardSimServer -> jCardSim -> the real
Satochip / SeedKeeper applet. No APDU is answered by Python on this side.

Needs a running card_service and a lease:

    cardservice/issue_lease.py run/leases.json --lease-id browser --cards satochip-1 seedkeeper-1 --quiet > run/token
    CARDSERVICE_URL=ws://127.0.0.1:8765 CARDSERVICE_TOKEN_FILE=run/token \
        python3 test/test_cards_remote.py
"""

import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import harness
from harness import Log, check, report
from test_cards_browser import EMPTY, back_to_home, open_card_info, press  # noqa: E402


def open_satochip_info(page, log):
    """Tools -> Smartcard -> Satochip -> Card Settings -> Card Info, the menu a
    Satochip answers: the SeedKeeper menu's Card Info filters for a SeedKeeper
    applet, and a Satochip-only card does not have one (pysatochip then reports
    'No suitable card found', which is the card being honest, not a fault)."""
    press(page, "ArrowDown")            # Scan -> Tools, a 2x2 grid
    press(page, "Enter")
    press(page, "ArrowDown", 3)         # new seed, new seed, passwords, [smartcard]
    press(page, "Enter")
    press(page, "ArrowDown")            # SeedKeeper -> [Satochip]; B13 has no Common
    press(page, "Enter")                # Satochip functions
    press(page, "ArrowDown", 5)         # Initialise, Xpub, Fingerprint, Descriptor, PSBT -> [Card Settings]
    press(page, "Enter")
    press(page, "Enter")                # Card Info, first in the list


def open_card_info_for(page, log, card_type):
    if card_type == "satochip":
        open_satochip_info(page, log)
    else:
        open_card_info(page, log)

from playwright.sync_api import sync_playwright

SERVICE_URL = os.environ.get("CARDSERVICE_URL", "ws://127.0.0.1:8765")
TOKEN_FILE = os.environ.get("CARDSERVICE_TOKEN_FILE")
TOKEN = os.environ.get("CARDSERVICE_TOKEN") or (open(TOKEN_FILE, encoding="utf-8").read().strip() if TOKEN_FILE else "")
FIRST_CARD = os.environ.get("REMOTE_CARD", "satochip-1")
FIRST_TYPE = os.environ.get("REMOTE_TYPE", "satochip")


def main() -> int:
    if not TOKEN:
        sys.exit("no lease token: set CARDSERVICE_TOKEN or CARDSERVICE_TOKEN_FILE")
    # Against a deployed VM the page is HTTPS under the lab's own CA. Chromium
    # on this host has no certutil to import it, so the test's browser trusts
    # exactly that one key: an SPKI pin, not ignore_https_errors (every other
    # certificate is still verified as usual). SIM_CA_SPKI = base64 sha256 of
    # the CA's SubjectPublicKeyInfo (see vm/run-demo.sh --ca).
    args = []
    spki = os.environ.get("SIM_CA_SPKI")
    if spki:
        args.append("--ignore-certificate-errors-spki-list=" + spki)
    # SIM_CHROMIUM: a browser build already on the host (another Playwright
    # pin's), instead of re-downloading this pin's own.
    launch = {"args": args}
    if os.environ.get("SIM_CHROMIUM"):
        launch["executable_path"] = os.environ["SIM_CHROMIUM"]
    with sync_playwright() as p:
        browser = p.chromium.launch(**launch)
        context = browser.new_context(viewport={"width": 900, "height": 1200})
        page = context.new_page()
        log = Log(page)
        # Without ?cardservice= the page is upstream's: three simulated cards, no
        # remote slot (what a public deployment shows). With it, the slot is
        # there and the endpoint is pre-filled.
        page.goto(harness.wallet_url())
        log.wait(r"display\(\) enter: MainMenuScreen", 300, "the wallet to boot")
        log.wait(r"\[card\] tray attached", 30, "the card tray to reach Python")
        check("without ?cardservice= the tray is the three simulated cards only",
              page.locator(".cardtray-row .cardtray-card").count() == 3 and page.locator(".cardtray-remote").count() == 0)
        window = log.mark()
        page.goto(harness.wallet_url(cardservice=SERVICE_URL))
        # searched from the mark: the first boot's lines are still in the log
        log.wait(r"display\(\) enter: MainMenuScreen", 300, "the wallet to boot again", window)
        log.wait(r"\[card\] tray attached", 30, "the card tray to reach Python", window)
        check("the three simulated cards are still there",
              page.locator(".cardtray-row .cardtray-card").count() == 3)
        check("and the remote slot is mounted", page.locator(".cardtray-remote").count() == 1)
        check("the remote card cannot go in before a lease",
              page.locator(".cardtray-remote-card").is_disabled())

        print("\n(a) a wrong token is refused, and nothing reaches a card")
        page.locator(".cardtray-remote-url").fill(SERVICE_URL)
        page.locator(".cardtray-remote-token").fill("cls1_" + "x" * 40)
        page.locator(".cardtray-remote-connect").click()
        log_text = page.locator(".cardtray-remote-text")
        page.wait_for_function("document.querySelector('.cardtray-remote--ready') !== null || "
                               "/refused/.test(document.querySelector('.cardtray-remote-text').textContent)", timeout=20000)
        check("the status line says the lease was refused", "refused" in log_text.inner_text(), log_text.inner_text())
        check("the remote card is still locked", page.locator(".cardtray-remote-card").is_disabled())

        print("\n(b) the lease")
        page.locator(".cardtray-remote-token").fill(TOKEN)
        page.locator(".cardtray-remote-connect").click()
        page.wait_for_selector(".cardtray-remote--ready", timeout=20000)
        status = log_text.inner_text()
        check("connected: the lease and its cards are named", "lease " in status, status)
        check("the token is not kept in the field after use",
              page.locator(".cardtray-remote-token").input_value() == "")
        options = page.locator(".cardtray-remote-select option").all_inner_texts()
        check("the picker lists the leased cards", any(FIRST_CARD in o for o in options), " | ".join(options))
        check("the token never reaches the console",
              log.seen(re.escape(TOKEN)) is None)

        print(f"\n(c) {FIRST_CARD} in the reader")
        page.locator(".cardtray-remote-select").select_option(FIRST_CARD)
        page.locator(".cardtray-remote-card").click()
        check("the reader says a remote card is in",
              "Remote card inserted" in page.locator(".cardtray-slotlabel").inner_text(),
              page.locator(".cardtray-slotlabel").inner_text())
        check("its name is the leased card's", FIRST_CARD in page.locator(".cardtray-remote-card .cardtray-name").inner_text())
        window = log.mark()
        open_card_info_for(page, log, FIRST_TYPE)
        # The wallet's own observer notices the card, connects, and pysatochip
        # identifies it: the UID is CPLC+IIN+CIN hashed, and our side reads the
        # same three blobs off the replies it relayed, so the two must agree.
        log.wait(rf"\[card\] {re.escape(FIRST_CARD)} inserted", 120, "Python to see the remote card", window)
        check("Python sees the remote card", True)
        uid = log.wait(r"Found Card: ([0-9a-f]{40})", 120, "pysatochip to identify it", window).group(1)
        ours = log.wait(rf"\[card\] {re.escape(FIRST_CARD)} identity read off the wire: uid=([0-9a-f]{{40}})", 60,
                        "our passive UID to fill in", window).group(1)
        check("pysatochip's UID matches the one read off the relayed CPLC", ours == uid, uid[:16] + "…")
        # The wallet's Card Info prints the status dictionary it read from the
        # card: the version bytes are the applet's own, so they say which real
        # applet answered (Satochip v0.12 -> 0/5, SeedKeeper v0.2-0.1 -> 0/1).
        want = (r"'protocol_minor_version': 12, 'applet_major_version': 0, 'applet_minor_version': 5"
                if FIRST_TYPE == "satochip" else
                r"'protocol_minor_version': 2, 'applet_major_version': 0, 'applet_minor_version': 1")
        log.wait(want, 120, "the wallet to read the real applet's version", window)
        check(f"the real {FIRST_TYPE} applet's version reached the wallet", True)
        check("and it reports the secure channel the real applet requires",
              log.seen(r"'needs_secure_channel': True", window) is not None)
        # Card Info asks for status, so the tray now knows what the card is.
        log.wait(r"display\(\) enter: \w+", 60, "the wallet to react", window)
        pill = page.locator(".cardtray-remote-card .cardtray-pill").inner_text()
        check("the pill describes the real card's state (blank or initialised)",
              pill in ("blank", "initialised", "seeded"), f"pill={pill}")
        page.screenshot(path=harness.artifact("cards-remote-info.png"))
        back_to_home(page, log)
        check("the wallet is still driveable afterwards", True)

        print("\n(d) out of the reader")
        window = log.mark()
        page.locator(".cardtray-eject").click()
        check("ejecting empties the reader",
              page.locator(".cardtray-slotlabel").inner_text() == EMPTY)
        # pyscard's monitors are polled on the caller's thread, so the wallet
        # has to reach for a card before Python says it is gone (as upstream).
        open_card_info_for(page, log, FIRST_TYPE)
        log.wait(rf"\[card\] {re.escape(FIRST_CARD)} removed", 120, "Python to see it go", window)
        check("Python saw the removal", True)
        log.wait(r"\[card\] asked for a card, reader is empty", 60, "the reader to read as empty", window)
        check("and the reader reads as empty again", True)
        back_to_home(page, log)

        print("\n(e) a second leased card, with its own state")
        second = [o for o in options if FIRST_CARD not in o and "satochip" not in o] or [None]
        second_id = second[0].split(" ")[0] if second and second[0] else None
        if second_id:
            page.locator(".cardtray-remote-select").select_option(second_id)
            page.locator(".cardtray-remote-card").click()
            window = log.mark()
            open_card_info(page, log)
            log.wait(rf"\[card\] {re.escape(second_id)} inserted", 120, f"Python to see {second_id}", window)
            check(f"{second_id} is a different card", True)
            log.wait(r"Found Card: ([0-9a-f]{40})", 120, "pysatochip to identify it", window)
            uid2 = log.wait(r"Found Card: ([0-9a-f]{40})", 10, "the UID", window).group(1)
            check("with a different identity", uid2 != uid, uid2[:16] + "…")
            page.screenshot(path=harness.artifact("cards-remote-second.png"))
            back_to_home(page, log)
        else:
            print(f"  NOT_RUN  no second leased card in {options}")

        errors = [l for l in log.lines if l.startswith("PAGEERROR")]
        check("no page error", not errors, " | ".join(errors)[:200])
        browser.close()
    return report()


if __name__ == "__main__":
    sys.exit(main())
