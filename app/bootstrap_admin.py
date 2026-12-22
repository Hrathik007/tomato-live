"""Create a first admin identity and print its JWT once to the invoking terminal."""
from app.auth import issue_token
from app.db import SessionLocal
from app.models import Actor, Role


def main():
    with SessionLocal() as db:
        actor = Actor(role=Role.admin, capacity=0)
        db.add(actor)
        db.commit()
        print(f"Admin ID: {actor.id}")
        print(f"Bearer token: {issue_token(actor)}")
        print("Store the token in a secure secret manager; do not commit it.")


if __name__ == "__main__":
    main()

