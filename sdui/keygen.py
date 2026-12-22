"""python -m sdui.keygen           -> prints a fresh Ed25519 keypair.
python -m sdui.keygen --public  -> prints the PUBLIC key for the SDUI_SIGNING_KEY you already use
                                   (reads the environment or the .env next to where you run it).
Put private_b64 in SDUI_SIGNING_KEY (server env). Bake the public key into the Flutter shell
with --dart-define=SDUI_PUBLIC_KEY=<value> (see dart_defines.example.json)."""
import sys

from .signing import generate_keypair, public_key_b64

if __name__ == "__main__":
    if "--public" in sys.argv:
        try:
            from dotenv import load_dotenv
            load_dotenv()
        except ImportError:
            pass
        pub = public_key_b64()
        if not pub:
            sys.exit("SDUI_SIGNING_KEY is not set (checked the environment and .env)")
        print(pub)
    else:
        kp = generate_keypair()
        print(f"SDUI_SIGNING_KEY={kp['private_b64']}   # server env, keep secret")
        print(f"SHELL_PUBLIC_KEY={kp['public_b64']}    # compile into the app")