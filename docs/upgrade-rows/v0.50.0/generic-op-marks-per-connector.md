## Note
A connector package can now mark its own generic operations (op ids such as `POST:/v1/users`) for its own connector only: `declare_op_classes` and `declare_per_call_approval` take `product=` and `impl_id=`, and path parameter names do not matter. MEHO stores such a class on the connector's stored rows at start. A generic op id marked without a connector still holds for every connector, and MEHO logs the warning `generic_op_marked_without_connector` at start for it.

## Action
None for MEHO itself. If the server log shows `generic_op_marked_without_connector`, update the connector package that marks that op id to a release that names its connector.
