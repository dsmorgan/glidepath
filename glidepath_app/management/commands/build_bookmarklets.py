"""Build the bookmarklets' javascript: URLs from static/bookmarklets/*.js (#128)."""

from django.core.management.base import BaseCommand, CommandError

from glidepath_app import bookmarklets


class Command(BaseCommand):
    help = 'Write static/bookmarklets/built/<name>.txt from each static/bookmarklets/<name>.js.'

    def add_arguments(self, parser):
        parser.add_argument('--check', action='store_true',
                            help='Write nothing; exit non-zero if a built file is missing or stale.')

    def handle(self, *args, check=False, **options):
        stale = []
        bookmarklets.BUILT_DIR.mkdir(exist_ok=True)
        for name in bookmarklets.names():
            source = bookmarklets.source_path(name).read_text(encoding='utf-8')
            try:
                url = bookmarklets.build(source) + '\n'
            except bookmarklets.BookmarkletSourceError as exc:
                raise CommandError(f'{name}.js: {exc}') from exc
            path = bookmarklets.built_path(name)
            current = path.read_text(encoding='utf-8') if path.exists() else None
            if current == url:
                continue
            stale.append(name)
            if not check:
                path.write_text(url, encoding='utf-8')
                self.stdout.write(f'Built {path.name}')
        orphans = sorted({p.stem for p in bookmarklets.BUILT_DIR.glob('*.txt')}
                         - set(bookmarklets.names()))
        if check and (stale or orphans):
            raise CommandError('Out of date: ' + ', '.join(stale + [f'{o} (no source)' for o in orphans])
                               + '. Run manage.py build_bookmarklets.')
        if not stale:
            self.stdout.write('Bookmarklets are up to date.')
