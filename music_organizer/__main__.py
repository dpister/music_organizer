"""`python -m music_organizer` (with a console) or `pythonw -m music_organizer` (without): the launcher."""
import sys

from music_organizer.launcher import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
