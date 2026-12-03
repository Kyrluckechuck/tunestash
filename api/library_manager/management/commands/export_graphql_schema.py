"""
Print the GraphQL schema as SDL for frontend codegen.

Usage:
    docker compose exec -T web python manage.py export_graphql_schema

Printed SDL omits built-in directives, so codegen supplies its own. Remote
introspection would instead ship graphql-core's @deprecated definition, whose
DIRECTIVE_DEFINITION location graphql-js 16 cannot parse.
"""

from django.core.management.base import BaseCommand

from src.schema import schema


class Command(BaseCommand):
    help = "Print the GraphQL schema as SDL"

    def handle(self, *args, **options):
        self.stdout.write(schema.as_str())
