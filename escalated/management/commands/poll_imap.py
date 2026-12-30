import imaplib
import logging
import time

from django.core.management.base import BaseCommand, CommandError

from escalated.conf import get_setting

logger = logging.getLogger("escalated")


class Command(BaseCommand):
    help = "Poll an IMAP mailbox for new inbound emails and process them as tickets or replies."

    def add_arguments(self, parser):
        parser.add_argument(
            "--continuous",
            action="store_true",
            default=False,
            help="Run continuously, polling at a regular interval.",
        )
        parser.add_argument(
            "--interval",
            type=int,
            default=60,
            help="Polling interval in seconds when running continuously (default: 60).",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=50,
            help="Most messages to take per poll, oldest first (default: 50). The rest stay unread.",
        )

    def handle(self, *args, **options):
        if not get_setting("INBOUND_EMAIL_ENABLED"):
            self.stderr.write(
                self.style.ERROR(
                    "Inbound email processing is disabled. Set ESCALATED['INBOUND_EMAIL_ENABLED'] = True in settings."
                )
            )
            return

        host = get_setting("IMAP_HOST")
        if not host:
            self.stderr.write(self.style.ERROR("IMAP host not configured. Set ESCALATED['IMAP_HOST'] in settings."))
            return

        self.limit = options["limit"]
        if self.limit < 1:
            raise CommandError("--limit must be a whole number of 1 or more.")

        continuous = options["continuous"]
        interval = options["interval"]

        if continuous:
            self.stdout.write(f"Starting continuous IMAP polling (interval: {interval}s)...")
            while True:
                try:
                    self._poll_once()
                except KeyboardInterrupt:
                    self.stdout.write("\nStopping IMAP polling.")
                    break
                except Exception as exc:
                    self.stderr.write(self.style.ERROR(f"Error during IMAP poll: {exc}"))
                    logger.exception("Error during IMAP poll")

                time.sleep(interval)
        else:
            self._poll_once()

    def _poll_once(self):
        """Execute a single IMAP poll cycle."""
        from escalated.mail.adapters.imap import IMAPAdapter
        from escalated.services.inbound_email_service import InboundEmailService

        self.stdout.write("Connecting to IMAP server...")

        processed = 0
        failed = 0
        read = 0

        def handle(message, error, mailbox_id):
            nonlocal processed, failed, read
            inbound = self._process(InboundEmailService, message, error, mailbox_id)
            if inbound is not None and inbound.status == "processed":
                processed += 1
            else:
                failed += 1
            # Read once there is a record of the outcome, a failed one
            # included. One still pending is offered again later.
            done = inbound is not None and inbound.status != "pending"
            read += done
            return done

        try:
            count = IMAPAdapter().poll(handle, self.limit)
        except ConnectionError as exc:
            self.stderr.write(self.style.ERROR(f"IMAP connection failed: {exc}"))
            return
        except (imaplib.IMAP4.error, OSError) as exc:
            logger.error(f"IMAP poll stopped early: {exc}")
            self.stderr.write(
                self.style.ERROR(f"IMAP poll stopped early: {exc}. The other messages stay unread for the next poll.")
            )
            return

        if not count:
            self.stdout.write("No new messages found.")
            return

        self.stdout.write(self.style.SUCCESS(f"IMAP poll complete: {processed} processed, {failed} failed."))
        if count > read:
            self.stdout.write(f"{count - read} message(s) left unread for a later poll (--limit={self.limit}).")

    def _process(self, service, message, error, mailbox_id):
        """Process one message and return its record, or None when nothing could be recorded."""
        from escalated.mail.adapters.imap import MessageNotDownloaded

        try:
            if message is None:
                raise error or ValueError("Unreadable message.")
            inbound = service.process(message, adapter_name="imap")
        except (MessageNotDownloaded, *service.RETRYABLE) as exc:
            logger.error(f"IMAP message ({mailbox_id}) stays unread: {exc}")
            self.stdout.write(self.style.ERROR(f"  Left unread: {mailbox_id} ({exc})"))
            return None
        except Exception as exc:  # noqa: BLE001 - one message must not stop the others
            logger.error(f"Failed to process IMAP message ({mailbox_id}): {exc}")
            self.stdout.write(self.style.ERROR(f"  Failed: {mailbox_id} ({exc})"))
            try:
                return service.record_unreadable("imap", exc, message, mailbox_id)
            except Exception as record_exc:  # noqa: BLE001 - the database may be down
                logger.error(f"Could not record IMAP message ({mailbox_id}): {record_exc}")
                return None

        if inbound.status == "processed":
            self.stdout.write(self.style.SUCCESS(f"  Processed: {message.from_email} - {message.subject}"))
        else:
            self.stdout.write(
                self.style.ERROR(
                    f"  {inbound.get_status_display()}: {message.from_email} - {message.subject} "
                    f"({inbound.error_message})"
                )
            )
        return inbound
