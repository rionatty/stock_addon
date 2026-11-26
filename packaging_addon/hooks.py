app_name = "packaging_addon"
app_title = "Packaging Addon"
app_publisher = "CyveTech"
app_description = (
	"Flexible packaging and printing on ERPNext: weekly overtime, production wastage and recycling, "
	"and a ready demo"
)
app_email = "42210367+rionatty@users.noreply.github.com"
app_license = "mit"

# Production and stock come from ERPNext, attendance and payroll from HRMS.
required_apps = ["erpnext", "hrms"]

doc_events = {
	"Attendance": {
		# Weekly overtime (Payroll Settings): the week's hours beyond the weekly
		# hours go on the week's last worked day - see weekly_overtime.py.
		"on_submit": "packaging_addon.packaging_addon.weekly_overtime.on_attendance_change",
		"on_cancel": "packaging_addon.packaging_addon.weekly_overtime.on_attendance_change",
	},
}

# Weekly overtime settings on Payroll Settings, and "Recycled Material" on Item.
fixtures = [
	{"dt": "Custom Field", "filters": [["module", "=", "Packaging Addon"]]},
]
