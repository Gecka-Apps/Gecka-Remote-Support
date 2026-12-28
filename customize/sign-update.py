#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["cryptography"]
# ///
"""Sign the Windows update manifests of a published release.

Installed clients ignore a release until its manifests are uploaded, so signing is
what rolls it out. The keys stay outside the repository:

    sign-update.py keygen --id main --key <dir>/ed25519.pem
    sign-update.py sign v1.5.5 --key <dir>/ed25519.pem --tested <dir of the tested exe files>

keygen appends the public half to customize/update-keys, which apply.sh embeds.
sign only accepts release files identical to the tested ones: someone able to replace
a file on GitHub must not get it signed.
"""

import argparse
import base64
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

CUSTOMIZE = Path(__file__).resolve().parent
sys.path.insert(0, str(CUSTOMIZE.parent / "res/update"))
import generate_update_metadata as upstream  # noqa: E402

REPO = "Gecka-Apps/Gecka-Remote-Support"
RELEASES = f"https://github.com/{REPO}/releases/download"
PACKAGES = ("geckaremotesupport", "geckaquicksupport")
KEYS_FILE = CUSTOMIZE / "update-keys"
TAG = re.compile(r"v(\d+\.\d+\.\d+(?:\.[1-9])?)")


def public_hex(private):
    return private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    ).hex()


def trusted_keys(path):
    lines = path.read_text().splitlines() if path.exists() else []
    return dict(
        line.split()[:2] for line in lines if line.strip() and not line.startswith("#")
    )


def keygen(args):
    if not re.fullmatch(r"[a-z0-9-]+", args.id):
        sys.exit("key id: lowercase letters, digits and hyphens only")
    if args.id in trusted_keys(args.keys_file):
        sys.exit(f"{args.id} is already in {args.keys_file}")
    private = ed25519.Ed25519PrivateKey.generate()
    pem = private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    try:
        args.key.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(args.key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as error:
        sys.exit(f"no key created: {error}")
    with os.fdopen(fd, "wb") as handle:
        handle.write(pem)
    with args.keys_file.open("a") as handle:
        handle.write(f"{args.id} {public_hex(private)}\n")
    print(f"private key: {args.key}")
    print(f"public key added to {args.keys_file}")


def sign(args):
    match = TAG.fullmatch(args.tag)
    if not match:
        sys.exit("clients only accept tags like v1.5.5 or v1.5.5.1")
    version = match.group(1)
    names = {package: f"{package}-windows-x86_64.exe" for package in PACKAGES}
    missing = [name for name in names.values() if not (args.tested / name).is_file()]
    if missing:
        sys.exit(f"not in {args.tested}: {', '.join(missing)}")

    private = serialization.load_pem_private_key(args.key.read_bytes(), password=None)
    if not isinstance(private, ed25519.Ed25519PrivateKey):
        sys.exit(f"{args.key} is not an Ed25519 key")
    ids = {value: name for name, value in trusted_keys(args.keys_file).items()}
    key_id = ids.get(public_hex(private))
    if key_id is None:
        sys.exit(f"{args.key} is not one of the keys in {args.keys_file}")

    upstream.KEY_ID = key_id
    seed = private.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )
    os.environ[upstream.PUBLIC_KEY_ENV] = base64.b64encode(
        bytes.fromhex(public_hex(private))
    ).decode()

    with tempfile.TemporaryDirectory(prefix="gecka-update-") as tmp:
        out = args.output or Path(tmp) / "manifests"
        out.mkdir(parents=True, exist_ok=True)
        files = []
        for package, name in names.items():
            subprocess.run(
                ["gh", "release", "download", args.tag, "--repo", REPO, "--dir", tmp, "--pattern", name],
                check=True,
            )
            if upstream.sha256_hex(Path(tmp) / name) != upstream.sha256_hex(args.tested / name):
                sys.exit(f"{name} on GitHub is not the tested file, nothing signed")

        for package, name in names.items():
            exe = Path(tmp) / name
            common = {
                "version": version,
                "release_id": args.tag,
                "package_id": package,
                "release_base_url": RELEASES,
            }
            manifest = out / f"{package}-update.json"
            signature = out / f"{package}-update.json.sig"
            os.environ[upstream.SEED_ENV] = base64.b64encode(seed).decode()
            try:
                upstream.command_sign(argparse.Namespace(
                    artifact=[["windows", "x86_64", "exe", str(exe)]],
                    published_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    metadata_out=str(manifest),
                    signature_out=str(signature),
                    **common,
                ))
            finally:
                del os.environ[upstream.SEED_ENV]
            upstream.command_verify(argparse.Namespace(
                metadata=str(manifest), signature=str(signature), artifact=[str(exe)], **common
            ))
            files += [str(manifest), str(signature)]
            print(f"{name}  sha256 {upstream.sha256_hex(exe)}")

        print(f"signed with {key_id}")
        if args.output:
            print(f"not uploaded, manifests are in {out}")
            return
        answer = input(f"Roll {args.tag} out to every installed Windows client? Type the tag to confirm: ")
        if answer.strip() != args.tag:
            sys.exit("nothing uploaded")
        subprocess.run(["gh", "release", "upload", args.tag, "--repo", REPO, *files], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--keys-file", type=Path, default=KEYS_FILE, help=argparse.SUPPRESS)
    commands = parser.add_subparsers(required=True)
    p = commands.add_parser("keygen", help="create a key pair")
    p.add_argument("--id", required=True, help="name of the key, never reused")
    p.add_argument("--key", type=Path, required=True, help="private key to create")
    p.set_defaults(func=keygen)
    p = commands.add_parser("sign", help="sign a release and upload its manifests")
    p.add_argument("tag")
    p.add_argument("--key", type=Path, required=True, help="private key")
    p.add_argument("--tested", type=Path, required=True, help="directory of the exe files that were tested")
    p.add_argument("--output", type=Path, help="write the manifests there, upload nothing")
    p.set_defaults(func=sign)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
