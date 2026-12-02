# Contributing

## Team member assignments

Names have not yet been provided. Replace **Unassigned** with the responsible team member before allocating work.

| Work area | Assigned member |
|---|---|
| Accounts, sessions, and security | Rowel |
| Classes and activities | Pombo |
| Submissions, grades, and notifications | Pombo |
| Interface and accessibility | Rowel |
| Testing and documentation | Villamor, Guides, Arrocena, Olayvar, Sinangote |

Update [FEATURES.md](FEATURES.md) when feature ownership is agreed.

## Branch names

Create a short, descriptive branch from the team's agreed integration branch:

- `feature/student-search`
- `fix/submission-validation`
- `docs/setup-guide`
- `test/class-enrollment`

Before branching, inspect local changes and coordinate integration-branch updates. Do not overwrite another contributor's work.

## Commit messages

Use a concise imperative subject with a category, for example:

- `feat: add teacher notifications`
- `fix: validate upload size`
- `docs: clarify LAN setup`
- `test: cover resubmission permissions`

Keep commits focused and do not commit `data/`, uploaded work, passwords, or generated Python files.

## Pull requests and merging

1. Describe the change, relevant feature, testing performed, and any limitations.
2. Run `python -m unittest -v` and include results in the pull request.
3. Request a teammate's review; address feedback and resolve conflicts without discarding others' changes.
4. Merge after the required review and checks pass, following the team's chosen merge policy.
5. Update documentation and feature assignments when behavior or ownership changes.
6. Review `progress.md` before committing. The tracker records file-level changes and likely feature areas; add any meaningful feature details that cannot be inferred automatically.
