"""Dedicated owner-local diagnostic entry point with non-creating path resolution."""
from penpal.utils.paths import read_only_data_dir_resolution


def main():
    with read_only_data_dir_resolution():
        # Importing sources normally constructs the default registries and
        # approval stores. Path resolution above prevents their initialization
        # from creating or chmodding the owner's data directory.
        from penpal.sources.verify_evidence import main as command

        command()
