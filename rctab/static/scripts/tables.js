"use strict";

$(document).ready( function () {
    // Only run on the main page
    if ($('#subscription_table_all').length > 0) {
        const table = $('#subscription_table_all').DataTable({
            columnDefs: [
                { orderable: false, targets: 0 }
            ],
            order: [[2, 'asc']],
            paging: false,
        });
        const showAbolished = document.getElementById('show_abolished_checkbox');

        function filterSubscriptions() {
            // Only non-abolished rows have an empty search value in the icon column.
            table.column(0).search(showAbolished.checked ? '' : '^$', true, false).draw();
        }

        showAbolished.addEventListener('change', filterSubscriptions);
        filterSubscriptions();
    }
} );
