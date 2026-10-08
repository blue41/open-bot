import os

# Never touch the real macOS Keychain from tests: set before openbot.vault is imported.
os.environ["OPENBOT_SECRETS_BACKEND"] = "memory"
