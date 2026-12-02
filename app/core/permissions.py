from app.models.enums import Role

ADMIN = "admin.manage"
STUDENTS_READ = "students.read"
STUDENTS_WRITE = "students.write"
ADMISSIONS = "admissions.manage"
ATTENDANCE_READ = "attendance.read"
ATTENDANCE_WRITE = "attendance.write"
ACADEMICS_WRITE = "academics.write"
SCORES_WRITE = "scores.write"
RESULTS_READ = "results.read"
RESULTS_PUBLISH = "results.publish"
FEES_READ = "fees.read"
FEES_MANAGE = "fees.manage"
FINANCE_MANAGE = "finance.manage"
HR_READ = "hr.read"
HR_MANAGE = "hr.manage"
PAYROLL_MANAGE = "payroll.manage"
COMMS_SEND = "comms.send"
COMMS_PUBLISH = "comms.publish"
INVENTORY_MANAGE = "inventory.manage"
LIBRARY_MANAGE = "library.manage"
ANALYTICS_READ = "analytics.read"
EXPORT_DATA = "data.export"
BEHAVIOUR_WRITE = "behaviour.write"
COMPLAINTS_MANAGE = "complaints.manage"

ALL_PERMISSIONS = sorted(
    {
        ADMIN,
        STUDENTS_READ,
        STUDENTS_WRITE,
        ADMISSIONS,
        ATTENDANCE_READ,
        ATTENDANCE_WRITE,
        ACADEMICS_WRITE,
        SCORES_WRITE,
        RESULTS_READ,
        RESULTS_PUBLISH,
        FEES_READ,
        FEES_MANAGE,
        FINANCE_MANAGE,
        HR_READ,
        HR_MANAGE,
        PAYROLL_MANAGE,
        COMMS_SEND,
        COMMS_PUBLISH,
        INVENTORY_MANAGE,
        LIBRARY_MANAGE,
        ANALYTICS_READ,
        EXPORT_DATA,
        BEHAVIOUR_WRITE,
        COMPLAINTS_MANAGE,
    }
)

DEFAULT_ROLE_PERMISSIONS: dict[Role, set[str]] = {
    Role.director: set(ALL_PERMISSIONS),
    Role.headmaster: set(ALL_PERMISSIONS) - {PAYROLL_MANAGE},
    Role.teacher: {
        STUDENTS_READ,
        ATTENDANCE_READ,
        ATTENDANCE_WRITE,
        ACADEMICS_WRITE,
        SCORES_WRITE,
        RESULTS_READ,
        COMMS_SEND,
        BEHAVIOUR_WRITE,
        LIBRARY_MANAGE,
    },
    Role.accountant: {
        STUDENTS_READ,
        FEES_READ,
        FEES_MANAGE,
        FINANCE_MANAGE,
        PAYROLL_MANAGE,
        HR_READ,
        COMMS_SEND,
        ANALYTICS_READ,
        EXPORT_DATA,
    },
    Role.parent: set(),
    Role.student: set(),
}

LOCKED_PERMISSIONS: dict[Role, set[str]] = {Role.director: set(ALL_PERMISSIONS)}
