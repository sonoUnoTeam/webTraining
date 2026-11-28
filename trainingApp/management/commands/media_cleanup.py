from django.core.management.base import BaseCommand, CommandError

from trainingApp import media_cleanup


class Command(BaseCommand):
    help = (
        "Keep one file per content for question images and sounds and move orphan files to "
        "MEDIA_QUARANTINE_ROOT. Without options it only prints the plan (changes nothing)."
    )

    def add_arguments(self, parser):
        action = parser.add_mutually_exclusive_group()
        action.add_argument(
            "--apply", action="store_true", help="Apply the plan (writes a manifest)."
        )
        action.add_argument(
            "--undo", metavar="RUN", help="Restore files and question paths of a run."
        )
        action.add_argument(
            "--purge", metavar="RUN", help="Permanently delete the quarantine of a run."
        )
        action.add_argument(
            "--list", action="store_true", help="List runs kept in quarantine."
        )

    def handle(self, *args, **options):
        try:
            if options["undo"]:
                self.undo(options["undo"])
            elif options["purge"]:
                media_cleanup.purge_run(options["purge"])
                self.stdout.write(f"Run {options['purge']} purged.")
            elif options["list"]:
                self.list_runs()
            else:
                self.plan_or_apply(options["apply"])
        except media_cleanup.CleanupError as error:
            raise CommandError(str(error)) from error

    def plan_or_apply(self, apply):
        plan = media_cleanup.build_plan()
        for line in plan.summary_lines():
            self.stdout.write(line)
        if not apply:
            self.stdout.write("\nDry run: nothing was changed. Use --apply to run it.")
            return
        manifest = media_cleanup.apply_plan(plan)
        self.stdout.write(
            f"\nRun {manifest['run']} applied: {len(manifest['copied'])} files copied, "
            f"{len(manifest['reassigned'])} question fields updated, "
            f"{len(manifest['quarantined'])} files moved to quarantine."
        )
        self.stdout.write(
            f"Undo with: manage.py media_cleanup --undo {manifest['run']}"
        )

    def undo(self, run_id):
        result = media_cleanup.undo_run(run_id)
        self.stdout.write(
            f"Run {run_id} undone: {len(result['restored'])} files restored, "
            f"{len(result['manifest']['reassigned'])} question fields reverted, "
            f"{len(result['removed'])} copied files removed."
        )

    def list_runs(self):
        runs = media_cleanup.list_runs()
        if not runs:
            self.stdout.write("No runs in quarantine.")
        for manifest in runs:
            self.stdout.write(
                f"{manifest['run']}  {manifest['status']:<10}  "
                f"{len(manifest['quarantined'])} files in quarantine"
            )
