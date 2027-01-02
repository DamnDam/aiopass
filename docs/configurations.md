# Multiple AIOStreams configurations

The env-defined instance (`AIO_URL` + `AIO_CREDENTIAL`) is always the
**default** configuration. On the Operator tab's **Configurations** card the
operator can add more, each with a name, its own URL (blank: the default
instance's) and its own `uuid:password` — the credential is validated
against the instance before it is stored and never shown again. On the
Profiles tab every user mapping also names a configuration, so a user's
landing page, device sessions and Quick Connect approvals all happen
against *their* instance/profile. Configurations still in use by a mapping
can't be removed until their users are remapped. Named configurations live
in `/data/configs.db` on the same volume.

Operators get a "Viewing configuration" dropdown in the sidebar
(Home/Devices/Activity/Operator; the choice persists in a cookie): view-only —
the cards follow it, each user's stored mapping and pages stay on their own
configuration. An approval submitted while another configuration is viewed
targets that configuration (its profiles fill the target dropdown); otherwise
the operator's own mapping decides. In the sidebar the operator pages are
grouped under their own **Admin** section.
