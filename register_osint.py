"""Run explicitly from an operator terminal, never on service startup."""
import argparse
import getpass
import warnings


def register(origin, token):
    from usermgr_client import register_app
    return register_app(origin, "osint", "Social OSINT Query Console", "/osint/", token)


def main():
    from usermgr_client import RegistrationError
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", required=True, help="UserMgr HTTPS origin")
    args = parser.parse_args()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            register(args.origin, getpass.getpass("One-time registration token: "))
    except RegistrationError as exc:
        parser.error(str(exc))
    except (getpass.GetPassWarning, OSError, EOFError):
        parser.error("Use a private terminal with hidden input.")
    print("Registration pending. Check and approve it in UserMgr before assigning grants.")


if __name__ == "__main__":
    main()
