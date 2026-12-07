from __future__ import annotations

from .base import ComponentBuilder


class SeederSelector(ComponentBuilder):
    def __init__(self, interpreter, parser) -> None:
        possible = self.options("virtualenv.seed")
        super().__init__(interpreter, parser, "seeder", possible)

    def add_selector_arg_parse(self, name, choices):
        self.parser.add_argument(
            f"--{name}",
            choices=choices,
            default=self._get_default(),
            required=False,
            help="seed packages install method",
        )
        self.parser.add_argument(
            "--no-seed",
            "--without-pip",
            help="do not install seed packages",
            action="store_true",
            dest="no_seed",
        )
        self.parser.add_argument(
            "--stable-seed-links",
            dest="stable_seed_links",
            action="store_true",
            help=(
                "install every seed package of the new environment as a symlink into a stable, "
                "reset-proof part of the app data cache, and write a seed-origin.json manifest in "
                "the environment (Linux only, requires the app-data seeder with a persistent, "
                "writable app data cache and at least one seed package)"
            ),
            default=False,
        )

    @staticmethod
    def _get_default():
        return "app-data"

    def handle_selected_arg_parse(self, options):
        return super().handle_selected_arg_parse(options)

    def create(self, options):
        return self._impl_class(options)


__all__ = [
    "SeederSelector",
]
