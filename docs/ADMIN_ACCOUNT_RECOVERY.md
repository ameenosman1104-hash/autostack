# Administrator account: first setup and recovery

AutoStack never creates an administrator by itself, and there is no web page for it. Both are done on the server.
On Render: open the `autostack` service, then **Shell**. The shell already starts in the app folder.

## Recover a forgotten password
1. Take a backup of the data folder.
2. `python manage_admin.py list` shows the database in use (live: `/var/data/data/main.db`) and the administrator usernames.
3. `python manage_admin.py reset USERNAME`, then type the username again to confirm.
4. Type the new password twice. Nothing appears while you type. The normal rules apply: at least 10 characters, not
   common, and without your username, email or business name.
5. Sign in on the website. Every device that was signed in must sign in again.

Shop data, settings, the administrator's privileges and the AutoStack AI owner code are not changed. A disabled
administrator becomes active again. A connected Google account stays connected.

## First administrator on a new installation
1. Start AutoStack once, so that its database exists.
2. `python manage_admin.py create`. It works only while no administrator exists.

If the command warns that shop databases belong to no account, the main database was probably lost: stop, and restore
`main.db` from a backup instead.

Never type a password on the command line: it would stay in the shell history.

## Restoring the main database
Stop AutoStack, restore the **whole** data folder from one backup (`main.db`, `tenants`, `.session_key`, `.encryption_key`)
together with the invoices folder, then start it. New accounts never open existing shop databases, but accounts already
inside a restored `main.db` open the shop file with their number. So never combine a `main.db` with the shop files of a
different installation, and remember that an older `main.db` brings back old passwords and accounts deleted since.
