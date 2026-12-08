#!/usr/bin/env python3
"""ONE source for ADR-0161 S5's configuration of the nine simulated systems — written out as three files that must
never drift apart:

  catalogue.json          the shared operation catalogue entries (integration.operation; the platform steward's)
  bindings.json           which system performs each operation (integration.binding; carried by the organisation's
                          package — the same in every environment)
  simulated-systems.json  how to reach and talk to each system (the runner's MAPPING_JSON; an ENVIRONMENT setting,
                          never packaged): staging/development point at the simulators, production at the real systems
                          under the SAME system names — no process, binding or runner change.

Catalogue field names are the platform's (snake_case, ISO dates, lower-case codes); every vendor name, code, date
format, envelope and error body lives only in the mapping. Run: python3 build_simulated.py  (writes next to itself)."""
import json, os

HERE = os.path.dirname(os.path.abspath(__file__))
RUNNER = "ds:airawatdeveloper:driver/operation-runner"
CAT, BIND, SYSTEMS = [], [], {}


def inv(codes):
    """catalogue → vendor codes, inverted for responses (vendor → catalogue)."""
    return {str(v): k for k, v in codes.items()}


def F(name, typ="string", desc=None):
    return {"name": name, "type": typ, **({"description": desc} if desc else {})}


def system(name, url, secret, errors, paging, item=None):
    SYSTEMS[name] = {"system": name, "source_url": url, "secret": secret, "errors": errors, "paging": paging,
                     "operations": {}, **({"_item": item} if item else {})}


def op(sysname, cat, verb, subject, side, vop, method, path, en, ar, desc, params=(), required=(), optional=(),
       path_params=None, request=None, query=None, fields=None, items=None, completion=None, tries=3):
    """One catalogue operation + its binding + its translation for one system."""
    CAT.append({"schema": "integration.operation", "id": "ds:airawat:integration/operation/" + cat, "tenant": "airawat",
                "name": cat, "verb": verb, "subject": subject, "side_effect": side,
                "required_fields": [F(*f) if isinstance(f, tuple) else F(f) for f in required],
                "optional_fields": [F(*f) if isinstance(f, tuple) else F(f) for f in optional],
                "params": list(params), "titles": {"en": en, "ar": ar}, "description": desc, "status": "active"})
    BIND.append({"operation": cat, "system": sysname, "component": RUNNER, "system_operation": vop,
                 "note": "simulated %s (staging/development)" % sysname})
    m = SYSTEMS[sysname]
    assert vop not in m["operations"], "mapping entry %s.%s defined twice" % (sysname, vop)
    o = {"method": method, "path": path, "side_effect": side, "tries": tries}
    if path_params:
        o["path_params"] = path_params
    if request:
        o["request"] = request
    if query:
        o["query"] = query
    if fields is not None:
        if items:
            o["response"] = {"items": items, "fields": fields, "all_pages": True, "max_items": 200}
        else:
            o["response"] = {**({"item": m["_item"]} if m.get("_item") else {}), "fields": fields}
    if completion:
        o["completion"] = completion
    m["operations"][vop] = o


B = "http://sim-systems:8120/"
ENVIRONMENTS = ("dev", "staging")          # the simulator's instances (SIM_INSTANCES on sim-systems)

# ---- Admissions & CRM ------------------------------------------------------------------------------------------
system("admissions", B + "admissions", "ADMISSIONS_API_KEY", {"code": "errorCode", "message": "message"},
       {"style": "cursor", "cursor_param": "pageToken", "limit_param": "pageSize", "next": "nextPageToken", "total": "totalSize"})
STAGE = {"submitted": "SUBMITTED", "under_review": "UNDER_REVIEW", "waitlisted": "WAITLISTED", "offered": "OFFERED",
         "accepted": "ACCEPTED", "declined": "DECLINED", "rejected": "REJECTED", "withdrawn": "WITHDRAWN", "enrolled": "ENROLLED"}
APP = {"application_id": "applicationId", "applicant_name": "applicantFirstLast", "applicant_name_ar": "applicantFirstLastAr",
       "programme_id": "programmeCode", "intake": "intake", "status": {"from": "stage", "codes": inv(STAGE)}, "score": "score",
       "submitted_at": "submittedAt", "student_id": "studentId"}
op("admissions", "education.get_application", "registry.read", "education.application", "none", "GetApplication", "GET",
   "/applications/{applicationId}", "Get an application", "عرض طلب قبول", "One admission application and where it stands.",
   params=["application_id"], path_params={"applicationId": "$params.application_id"}, fields=APP)
op("admissions", "education.search_applications", "registry.query", "education.application", "none", "SearchApplications", "GET",
   "/applications", "Search applications", "البحث في طلبات القبول", "Applications by status, programme, intake or applicant name.",
   optional=["status", "programme_id", "intake", "name"],
   query={"stage": {"from": "$body.status", "codes": STAGE}, "programmeCode": "$body.programme_id", "intake": "$body.intake",
          "applicantFirstLast": "$body.name"}, fields=APP, items="records")
op("admissions", "education.update_application_status", "lifecycle.update", "education.application", "updates",
   "UpdateApplicationStatus", "PATCH", "/applications/{applicationId}", "Change an application's status", "تغيير حالة طلب القبول",
   "Moves an application to its next stage; the admissions system refuses a move it does not allow.",
   params=["application_id"], required=["status"], path_params={"applicationId": "$params.application_id"},
   request={"stage": {"from": "$body.status", "codes": STAGE}}, fields=APP)
op("admissions", "education.create_admission_offer", "registry.write", "education.admission_offer", "creates",
   "CreateAdmissionOffer", "POST", "/applications/{applicationId}/offers", "Make an admission offer", "إصدار عرض قبول",
   "Issues an offer to an application under review or waitlisted; a conditional offer states its conditions.",
   params=["application_id"], required=["offer_type"], optional=["conditions", ("expires_on", "date")],
   path_params={"applicationId": "$params.application_id"},
   request={"offerType": {"from": "$body.offer_type", "codes": {"unconditional": "UNCONDITIONAL", "conditional": "CONDITIONAL"}},
            "conditions": "$body.conditions", "expiresOn": "$body.expires_on"},
   fields={"offer_id": "offerId", "application_id": "applicationId", "offer_type": {"from": "offerType", "codes": {"UNCONDITIONAL": "unconditional", "CONDITIONAL": "conditional"}},
           "status": {"from": "status", "codes": {"ISSUED": "issued"}}})
op("admissions", "education.log_enquiry", "registry.write", "education.enquiry", "creates", "LogEnquiry", "POST", "/enquiries",
   "Log an enquiry", "تسجيل استفسار", "Records a prospective student's enquiry.",
   required=["channel", "subject", "contact_email"], optional=["programme_id"],
   request={"channel": {"from": "$body.channel", "codes": {"web": "WEB", "email": "EMAIL", "phone": "PHONE", "walk_in": "WALK_IN", "chat": "CHAT"}},
            "subject": "$body.subject", "contactEmail": "$body.contact_email", "programmeCode": "$body.programme_id"},
   fields={"enquiry_id": "enquiryId", "status": {"from": "status", "codes": {"OPEN": "open", "ANSWERED": "answered", "CLOSED": "closed"}}})
op("admissions", "education.get_enquiry", "registry.read", "education.enquiry", "none", "GetEnquiry", "GET", "/enquiries/{enquiryId}",
   "Get an enquiry", "عرض استفسار", "One enquiry and its status.", params=["enquiry_id"],
   path_params={"enquiryId": "$params.enquiry_id"},
   fields={"enquiry_id": "enquiryId", "channel": {"from": "channel", "codes": {"WEB": "web", "EMAIL": "email", "PHONE": "phone", "WALK_IN": "walk_in", "CHAT": "chat"}},
           "subject": "subject", "contact_email": "contactEmail", "status": {"from": "status", "codes": {"OPEN": "open", "ANSWERED": "answered", "CLOSED": "closed"}},
           "opened_at": "openedAt"})

# ---- Learning Management -----------------------------------------------------------------------------------------
system("lms", B + "lms", "LMS_API_KEY", {"code": "errorcode", "message": "message"},
       {"style": "offset", "offset_param": "offset", "limit_param": "limit", "next": "nextoffset", "total": "total"})
SUB = {"activity_id": "cmid", "course_id": "courseid", "student_id": "userid", "status": {"from": "status", "codes": {"new": "not_submitted", "submitted": "submitted", "graded": "graded"}},
       "grade": "grade", "submitted_at": {"from": "timemodified", "date": "epoch"}, "similarity_pct": "similarity"}
op("lms", "education.get_course", "registry.read", "education.course", "none", "GetCourse", "GET", "/courses/{courseid}",
   "Get a course (learning)", "عرض مقرر", "A course as the learning management system holds it.", params=["course_id"],
   path_params={"courseid": "$params.course_id"},
   fields={"course_id": "courseid", "title": "fullname", "short_name": "shortname", "programme_id": "programme", "visible": {"from": "visible", "codes": {"1": True, "0": False}}})
op("lms", "education.get_learning_activity", "registry.read", "education.learning_activity", "none", "GetLearningActivity", "GET",
   "/activities/{cmid}", "Get a learning activity", "عرض نشاط تعليمي", "An assignment or quiz: its course, due date and maximum grade.",
   params=["activity_id"], path_params={"cmid": "$params.activity_id"},
   fields={"activity_id": "cmid", "course_id": "courseid", "kind": {"from": "modname", "codes": {"assign": "assignment", "quiz": "quiz"}},
           "name": "name", "due_at": {"from": "duedate", "date": "epoch"}, "max_grade": "maxgrade"})
op("lms", "education.get_assessment_results", "registry.query", "education.submission", "none", "GetAssessmentResults", "GET",
   "/users/{userid}/submissions", "Get a student's assessment results", "عرض نتائج تقييم الطالب",
   "A student's submissions and grades, optionally for one course.", params=["student_id"], optional=["course_id"],
   path_params={"userid": "$params.student_id"}, query={"courseid": "$body.course_id"}, fields=SUB, items="items")
op("lms", "education.list_submissions", "registry.query", "education.submission", "none", "ListSubmissions", "GET",
   "/activities/{cmid}/submissions", "List an activity's submissions", "عرض تسليمات نشاط",
   "Submissions for one activity, optionally one student's or by status.", params=["activity_id"], optional=["student_id", "status"],
   path_params={"cmid": "$params.activity_id"},
   query={"userid": "$body.student_id", "status": {"from": "$body.status", "codes": {"not_submitted": "new", "submitted": "submitted", "graded": "graded"}}},
   fields=SUB, items="items")
op("lms", "education.record_assessment_result", "registry.write", "education.assessment_result", "creates",
   "RecordAssessmentResult", "POST", "/activities/{cmid}/results", "Record an assessment result", "تسجيل نتيجة تقييم",
   "Records a student's grade for an activity; recording the same student's result again changes nothing.",
   params=["activity_id"], required=["student_id", ("grade", "number")], optional=["feedback"],
   path_params={"cmid": "$params.activity_id"},
   request={"userid": "$body.student_id", "grade": "$body.grade", "feedback": "$body.feedback"},
   fields={"result_id": "resultid", "activity_id": "cmid", "student_id": "userid", "grade": "grade"})

# ---- Finance & ERP -----------------------------------------------------------------------------------------------
system("finance", B + "finance", "FINANCE_API_KEY", {"code": "error.code", "message": "error.detail"},
       {"style": "page", "page_param": "page", "limit_param": "pageSize", "pages": "paging.pageCount", "total": "paging.totalRecords"},
       item="data")
DMY = "%d/%m/%Y"
INV_ST = {"received": "RCVD", "approved": "APPR", "on_hold": "HOLD", "paid": "PAID", "rejected": "RJCT"}
INVOICE = {"invoice_id": "invoiceNo", "supplier_id": "supplierCode", "supplier_reference": "supplierInvoiceRef",
           "purchase_order_id": "poNumber", "invoice_date": {"from": "invoiceDate", "date": DMY}, "due_date": {"from": "dueDate", "date": DMY},
           "total": "totalAmount", "currency": "currency", "status": {"from": "statusCode", "codes": inv(INV_ST)}}
BUDGET = {"cost_centre": "costCentreCode", "fiscal_year": "fiscalYear", "budget": "budgetAmount", "committed": "committedAmount",
          "spent": "spentAmount", "available": "availableAmount", "currency": "currency"}
PRQ_ST = {"pending": "PEND", "paid": "PAID", "rejected": "RJCT"}
op("finance", "finance.get_budget", "registry.read", "finance.budget", "none", "GetBudget", "GET", "/cost-centres/{costCentreCode}/budget",
   "Get a budget", "عرض الميزانية", "A cost centre's budget for the year: total, committed, spent and available.",
   params=["cost_centre"], path_params={"costCentreCode": "$params.cost_centre"}, fields=BUDGET)
op("finance", "finance.check_budget_availability", "registry.read", "finance.budget", "none", "CheckBudgetAvailability", "GET",
   "/cost-centres/{costCentreCode}/budget", "Check budget availability", "التحقق من توفر الميزانية",
   "Whether a cost centre has at least this amount available.", params=["cost_centre"], required=[("amount", "number")],
   path_params={"costCentreCode": "$params.cost_centre"},
   fields={"cost_centre": "costCentreCode", "available": "availableAmount", "amount": "$body.amount",
           "sufficient": {"compare": ["availableAmount", ">=", "$body.amount"]}, "currency": "currency"})
op("finance", "finance.get_invoice", "registry.read", "finance.supplier_invoice", "none", "GetInvoice", "GET", "/invoices/{invoiceNo}",
   "Get a supplier invoice", "عرض فاتورة مورد", "A supplier invoice: supplier, purchase order, dates, total and status.",
   params=["invoice_id"], path_params={"invoiceNo": "$params.invoice_id"}, fields=INVOICE)
op("finance", "finance.get_invoice_lines", "registry.query", "finance.supplier_invoice_line", "none", "GetInvoiceLines", "GET",
   "/invoices/{invoiceNo}/lines", "Get an invoice's lines", "عرض بنود الفاتورة", "The lines of a supplier invoice, each tied to its purchase-order line.",
   params=["invoice_id"], path_params={"invoiceNo": "$params.invoice_id"},
   fields={"line_id": "lineRef", "invoice_id": "invoiceNo", "purchase_order_line_id": "poLineId", "description": "description",
           "quantity": "quantity", "unit_price": "unitPrice", "amount": "lineAmount"}, items="data")
op("finance", "finance.list_invoices", "registry.query", "finance.supplier_invoice", "none", "ListInvoices", "GET", "/invoices",
   "List supplier invoices", "عرض فواتير الموردين", "Supplier invoices by status, supplier or purchase order.",
   optional=["status", "supplier_id", "purchase_order_id"],
   query={"statusCode": {"from": "$body.status", "codes": INV_ST}, "supplierCode": "$body.supplier_id", "poNumber": "$body.purchase_order_id"},
   fields=INVOICE, items="data")
op("finance", "finance.set_invoice_status", "lifecycle.update", "finance.supplier_invoice", "updates",
   "SetInvoiceStatus", "PATCH", "/invoices/{invoiceNo}", "Set an invoice's status", "تحديث حالة فاتورة المورد",
   "Approves, holds or rejects a supplier invoice after it is checked; Finance refuses a move it does not allow "
   "(received → approved, on hold or rejected; on hold → approved or rejected).",
   params=["invoice_id"], required=["status"], optional=["note"], path_params={"invoiceNo": "$params.invoice_id"},
   request={"statusCode": {"from": "$body.status", "codes": INV_ST}, "statusNote": "$body.note"}, fields=INVOICE)
op("finance", "finance.get_payment_status", "registry.read", "finance.payment", "none", "GetPaymentStatus", "GET", "/invoices/{invoiceNo}/payment",
   "Get an invoice's payment", "عرض حالة دفع الفاتورة", "Whether and when an invoice was paid.", params=["invoice_id"],
   path_params={"invoiceNo": "$params.invoice_id"},
   fields={"payment_id": "paymentRef", "invoice_id": "invoiceNo", "amount": "amount", "paid_on": {"from": "paidOn", "date": DMY},
           "status": {"from": "statusCode", "codes": {"SETTLED": "settled"}}})
op("finance", "finance.get_fee_account", "registry.read", "finance.fee_account", "none", "GetFeeAccount", "GET", "/students/{studentNo}/fee-account",
   "Get a student's fee account", "عرض حساب رسوم الطالب", "A student's fees for the term: charged, paid, balance and any hold.",
   params=["student_id"], path_params={"studentNo": "$params.student_id"},
   fields={"account_id": "accountNo", "student_id": "studentNo", "term": "termCode", "fee": "termFee", "paid": "paidAmount",
           "balance": "balance", "on_hold": {"from": "holdFlag", "codes": {"Y": True, "N": False}}, "currency": "currency"})
op("finance", "finance.commit_budget", "registry.write", "finance.commitment", "creates", "CommitBudget", "POST", "/commitments",
   "Commit budget", "حجز مبلغ من الميزانية", "Reserves an amount of a cost centre's budget; refused above what is available.",
   required=["cost_centre", ("amount", "number"), "reference"], optional=["description"],
   request={"costCentreCode": "$body.cost_centre", "amount": "$body.amount", "reference": "$body.reference", "description": "$body.description"},
   fields={"commitment_id": "commitmentId", "cost_centre": "costCentreCode", "amount": "amount", "status": {"from": "status", "codes": {"OPEN": "open"}}})
op("finance", "finance.record_fee_payment", "registry.write", "finance.fee_payment", "creates", "RecordFeePayment", "POST",
   "/fee-accounts/{accountNo}/payments", "Record a fee payment", "تسجيل دفعة رسوم",
   "Records a payment against a student's fee account; refused above the outstanding balance.",
   params=["account_id"], required=[("amount", "number"), "method"], optional=["reference", ("paid_on", "date")],
   path_params={"accountNo": "$params.account_id"},
   request={"amount": "$body.amount", "method": {"from": "$body.method", "codes": {"card": "CARD", "bank": "BANK", "cash": "CASH", "sponsor": "SPONSOR", "scholarship": "SCHOLARSHIP"}},
            "reference": "$body.reference", "paidOn": {"from": "$body.paid_on", "date": DMY}},
   fields={"receipt_id": "receiptNo", "account_id": "accountNo", "amount": "amount"})
op("finance", "finance.create_payment_request", "lifecycle.request", "finance.payment_request", "creates", "CreatePaymentRequest", "POST",
   "/payment-requests", "Request a payment", "طلب صرف دفعة",
   "Asks Finance to pay someone from a cost centre's budget. Accepted now and paid (or refused) later; above 50,000 it needs an approval reference.",
   required=["payee_name", ("amount", "number"), "cost_centre", "purpose"], optional=["payee_reference", "approval_reference"],
   request={"payeeName": "$body.payee_name", "payeeRef": "$body.payee_reference", "amount": "$body.amount",
            "costCentreCode": "$body.cost_centre", "purpose": "$body.purpose", "approvalRef": "$body.approval_reference"},
   fields={"request_id": "requestNo", "amount": "amount", "cost_centre": "costCentreCode",
           "status": {"from": "statusCode", "codes": inv(PRQ_ST)}, "reason": "rejectReason"},
   completion={"when_status": [202], "reference": "data.requestNo", "poll": {"method": "GET", "path": "/payment-requests/{ref}"},
               "field": "data.statusCode", "done": ["PAID"], "failed": ["RJCT"], "reason": "data.rejectReason", "every_s": 30, "max_s": 1800})

# ---- HRMS --------------------------------------------------------------------------------------------------------
system("hrms", B + "hrms", "HRMS_API_KEY", {"code": "error", "message": "message"},
       {"style": "offset", "offset_param": "offset", "limit_param": "limit", "next": "nextOffset", "total": "total"})
WT = {"employee": "EMPLOYEE", "contractor": "CONTRACTOR"}
WST = {"active": "ACTIVE", "on_leave": "ON_LEAVE", "pre_hire": "PRE_HIRE"}
LT = {"annual": "ANNUAL", "sick": "SICK"}
EMP = {"employee_id": "workerId", "name": "legalName", "name_ar": "legalNameLocal", "email": "workEmail", "position_id": "positionId",
       "department": "department", "employment_type": {"from": "workerType", "codes": inv(WT)}, "start_date": "hireDate",
       "status": {"from": "status", "codes": inv(WST)}, "manager_id": "managerId"}
DAYS = 0.125                                                  # the HRMS keeps leave in hours; the catalogue in days (8 h)
op("hrms", "hr.get_employee", "registry.read", "hr.employee", "none", "GetEmployee", "GET", "/workers/{workerId}",
   "Get an employee", "عرض بيانات موظف", "An employee's record: position, department, type, start date and status.",
   params=["employee_id"], path_params={"workerId": "$params.employee_id"}, fields=EMP)
op("hrms", "hr.search_employees", "registry.query", "hr.employee", "none", "SearchEmployees", "GET", "/workers",
   "Search employees", "البحث عن موظفين", "Employees by department, status or name.", optional=["department", "status", "name"],
   query={"department": "$body.department", "status": {"from": "$body.status", "codes": WST}, "legalName": "$body.name"}, fields=EMP, items="data")
op("hrms", "hr.get_leave_balance", "registry.query", "hr.leave_balance", "none", "GetLeaveBalance", "GET", "/workers/{workerId}/leave-balances",
   "Get leave balances", "عرض أرصدة الإجازات", "An employee's leave entitlement, taken and available, in days.",
   params=["employee_id"], optional=["leave_type"], path_params={"workerId": "$params.employee_id"},
   query={"leaveType": {"from": "$body.leave_type", "codes": LT}},
   fields={"leave_type": {"from": "leaveType", "codes": inv(LT)}, "year": "year",
           "entitled_days": {"from": "hoursEntitled", "scale": DAYS}, "taken_days": {"from": "hoursTaken", "scale": DAYS},
           "available_days": {"from": "hoursAvailable", "scale": DAYS}}, items="data")
op("hrms", "hr.get_candidate", "registry.read", "hr.candidate", "none", "GetCandidate", "GET", "/candidates/{candidateId}",
   "Get a candidate", "عرض بيانات مرشح", "A job candidate, the position applied for and their stage.", params=["candidate_id"],
   path_params={"candidateId": "$params.candidate_id"},
   fields={"candidate_id": "candidateId", "name": "fullName", "name_ar": "fullNameLocal", "email": "email",
           "position_id": "requisitionPositionId", "stage": {"from": "stage", "codes": {"SCREENING": "screening", "INTERVIEW": "interview", "OFFER": "offer", "HIRED": "hired"}},
           "offer_accepted": "offerAccepted", "expected_start": "expectedStart"})
op("hrms", "hr.create_employee_record", "registry.write", "hr.employee", "creates", "CreateEmployeeRecord", "POST", "/workers",
   "Create an employee record", "إنشاء سجل موظف",
   "Creates the employee record for a new hire into a vacant position; creating it again for the same candidate changes nothing.",
   required=["name", "position_id", ("start_date", "date"), "employment_type"], optional=["name_ar", "email", "candidate_id"],
   request={"legalName": "$body.name", "legalNameLocal": "$body.name_ar", "workEmail": "$body.email", "positionId": "$body.position_id",
            "hireDate": "$body.start_date", "workerType": {"from": "$body.employment_type", "codes": WT}, "candidateId": "$body.candidate_id"},
   fields={"employee_id": "workerId", "status": {"from": "status", "codes": inv(WST)}})
op("hrms", "hr.request_leave", "lifecycle.request", "hr.leave_request", "creates", "RequestLeave", "POST", "/workers/{workerId}/leave-requests",
   "Request leave", "طلب إجازة", "Requests leave in days; refused beyond the employee's balance.",
   params=["employee_id"], required=["leave_type", ("start_date", "date"), ("end_date", "date"), ("days", "number")], optional=["comment"],
   path_params={"workerId": "$params.employee_id"},
   request={"leaveType": {"from": "$body.leave_type", "codes": LT}, "startDate": "$body.start_date", "endDate": "$body.end_date",
            "hours": {"from": "$body.days", "scale": 8}, "comment": "$body.comment"},
   fields={"leave_request_id": "leaveRequestId", "days": {"from": "hours", "scale": DAYS}, "status": {"from": "status", "codes": {"SUBMITTED": "submitted"}}})
op("hrms", "hr.add_to_payroll", "registry.write", "hr.payroll_enrolment", "creates", "AddToPayroll", "POST", "/workers/{workerId}/payroll",
   "Add to payroll", "الإضافة إلى كشف الرواتب", "Enrols an employee in payroll; enrolling the same employee again changes nothing.",
   params=["employee_id"], required=["pay_group", ("annual_salary", "number"), "bank_account_reference"], optional=[("effective_from", "date")],
   path_params={"workerId": "$params.employee_id"},
   request={"payGroup": {"from": "$body.pay_group", "codes": {"academic": "ACADEMIC", "admin": "ADMIN", "contract": "CONTRACT"}},
            "annualSalary": "$body.annual_salary", "bankAccountRef": "$body.bank_account_reference", "effectiveFrom": "$body.effective_from"},
   fields={"payroll_id": "payrollId", "employee_id": "workerId", "status": {"from": "status", "codes": {"ACTIVE": "active"}}})

# ---- Procurement -------------------------------------------------------------------------------------------------
system("procurement", B + "procurement", "PROCUREMENT_API_KEY", {"code": "ErrorType", "message": "Message"},
       {"style": "offset", "offset_param": "offset", "limit_param": "limit", "next": "Next", "total": "Count"})
YMD = "%Y%m%d"
POST_ = {"open": "Open", "partially_received": "PartiallyReceived", "received": "Received", "closed": "Closed", "cancelled": "Cancelled"}
PO = {"purchase_order_id": "PONumber", "supplier_id": "SupplierId", "cost_centre": "CostCentre", "order_date": {"from": "OrderDate", "date": YMD},
      "status": {"from": "Status", "codes": inv(POST_)}, "total": "Total", "currency": "Currency"}
op("procurement", "procurement.get_supplier", "registry.read", "procurement.supplier", "none", "GetSupplier", "GET", "/suppliers/{SupplierId}",
   "Get a supplier", "عرض بيانات مورد", "A supplier: name, tax number, category, status and payment terms.", params=["supplier_id"],
   path_params={"SupplierId": "$params.supplier_id"},
   fields={"supplier_id": "SupplierId", "name": "Name", "tax_number": "TaxNo", "category": "Category",
           "status": {"from": "Status", "codes": {"Active": "active", "Blocked": "blocked"}}, "payment_terms_days": "PaymentTermsDays"})
op("procurement", "procurement.get_purchase_order", "registry.read", "procurement.purchase_order", "none", "GetPurchaseOrder", "GET",
   "/purchase-orders/{PONumber}", "Get a purchase order", "عرض أمر شراء", "A purchase order: supplier, cost centre, date, status and total.",
   params=["purchase_order_id"], path_params={"PONumber": "$params.purchase_order_id"}, fields=PO)
op("procurement", "procurement.get_purchase_order_lines", "registry.query", "procurement.purchase_order_line", "none", "GetPurchaseOrderLines", "GET",
   "/purchase-orders/{PONumber}/lines", "Get a purchase order's lines", "عرض بنود أمر الشراء", "What was ordered: quantity and unit price per line.",
   params=["purchase_order_id"], path_params={"PONumber": "$params.purchase_order_id"},
   fields={"line_id": "LineId", "purchase_order_id": "PONumber", "line_no": "LineNo", "description": "Description",
           "quantity": "Qty", "unit_price": "UnitPrice", "amount": "Amount"}, items="Results")
op("procurement", "procurement.list_open_purchase_orders", "registry.query", "procurement.purchase_order", "none", "ListOpenPurchaseOrders", "GET",
   "/purchase-orders", "List open purchase orders", "عرض أوامر الشراء المفتوحة", "Open purchase orders, optionally one supplier's or one cost centre's.",
   optional=["supplier_id", "cost_centre"],
   query={"Status": {"const": "Open"}, "SupplierId": "$body.supplier_id", "CostCentre": "$body.cost_centre"}, fields=PO, items="Results")
op("procurement", "procurement.get_goods_receipt", "registry.query", "procurement.goods_receipt", "none", "GetGoodsReceipt", "GET",
   "/purchase-orders/{PONumber}/receipts", "Get goods receipts", "عرض إيصالات الاستلام", "What has been received against a purchase order, per line.",
   params=["purchase_order_id"], path_params={"PONumber": "$params.purchase_order_id"},
   fields={"receipt_id": "GRNNo", "purchase_order_id": "PONumber", "line_id": "LineId", "received_quantity": "ReceivedQty",
           "received_on": {"from": "ReceivedDate", "date": YMD}, "received_by": "ReceivedBy"}, items="Results")
op("procurement", "procurement.create_purchase_requisition", "lifecycle.request", "procurement.requisition", "creates",
   "CreatePurchaseRequisition", "POST", "/requisitions", "Create a purchase requisition", "إنشاء طلب شراء",
   "Asks Procurement to buy something for a cost centre.",
   required=["cost_centre", "description", ("quantity", "number"), ("estimated_unit_price", "number"), "requested_by"],
   optional=[("needed_by", "date"), "supplier_id"],
   request={"CostCentre": "$body.cost_centre", "Description": "$body.description", "Qty": "$body.quantity", "EstUnitPrice": "$body.estimated_unit_price",
            "RequestedBy": "$body.requested_by", "NeededBy": {"from": "$body.needed_by", "date": YMD}, "SupplierId": "$body.supplier_id"},
   fields={"requisition_id": "ReqNo", "status": {"from": "Status", "codes": {"Submitted": "submitted"}}})
op("procurement", "procurement.record_goods_receipt", "registry.write", "procurement.goods_receipt", "creates", "RecordGoodsReceipt", "POST",
   "/purchase-orders/{PONumber}/receipts", "Record a goods receipt", "تسجيل استلام بضائع",
   "Records goods received against a purchase-order line; refused for an order that is not open or above the quantity ordered.",
   params=["purchase_order_id"], required=["line_id", ("received_quantity", "number")], optional=[("received_on", "date"), "received_by"],
   path_params={"PONumber": "$params.purchase_order_id"},
   request={"LineId": "$body.line_id", "ReceivedQty": "$body.received_quantity", "ReceivedDate": {"from": "$body.received_on", "date": YMD},
            "ReceivedBy": "$body.received_by"},
   fields={"receipt_id": "GRNNo", "purchase_order_id": "PONumber", "line_id": "LineId", "received_quantity": "ReceivedQty"})

# ---- Research ----------------------------------------------------------------------------------------------------
system("research", B + "research", "RESEARCH_API_KEY", {"code": "title", "message": "detail"},
       {"style": "cursor", "cursor_param": "page_token", "limit_param": "page_size", "next": "next_page_token", "total": "total_size"})
op("research", "research.get_grant", "registry.read", "research.grant", "none", "GetGrant", "GET", "/grants/{grant_ref}",
   "Get a grant", "عرض منحة بحثية", "A research grant: funder, principal investigator, amount, dates and status.", params=["grant_id"],
   path_params={"grant_ref": "$params.grant_id"},
   fields={"grant_id": "grant_ref", "title": "title", "funder": "funder", "principal_investigator_id": "pi_worker_ref",
           "award_amount": "award_amount", "cost_centre": "cost_centre", "start_date": "start_date", "end_date": "end_date", "status": "status"})
op("research", "research.get_research_project", "registry.read", "research.project", "none", "GetResearchProject", "GET", "/projects/{project_ref}",
   "Get a research project", "عرض مشروع بحثي", "A research project, its grant, lead and phase.", params=["project_id"],
   path_params={"project_ref": "$params.project_id"},
   fields={"project_id": "project_ref", "grant_id": "grant_ref", "title": "title", "lead_id": "lead_worker_ref", "phase": "phase"})
op("research", "research.get_publication_records", "registry.query", "research.publication", "none", "GetPublicationRecords", "GET", "/publications",
   "Get publication records", "عرض سجلات النشر", "Publications by author, project or year.", optional=["author_id", "project_id", ("year", "integer")],
   query={"author_worker_ref": "$body.author_id", "project_ref": "$body.project_id", "year": "$body.year"},
   fields={"publication_id": "publication_ref", "project_id": "project_ref", "author_id": "author_worker_ref", "title": "title",
           "venue": "venue", "year": "year", "doi": "doi"}, items="items")
op("research", "research.get_ethics_application", "registry.read", "research.ethics_application", "none", "GetEthicsApplication", "GET",
   "/ethics/{ethics_ref}", "Get an ethics application", "عرض طلب موافقة أخلاقية", "An ethics application and its decision.",
   params=["ethics_application_id"], path_params={"ethics_ref": "$params.ethics_application_id"},
   fields={"ethics_application_id": "ethics_ref", "project_id": "project_ref", "risk_level": "risk_level",
           "involves_human_participants": "involves_human_participants", "status": "status", "submitted_on": "submitted_on"})
op("research", "research.create_grant_application", "lifecycle.request", "research.grant_application", "creates", "CreateGrantApplication", "POST",
   "/grant-applications", "Create a grant application", "إنشاء طلب منحة", "Starts a grant application (draft) for a principal investigator.",
   required=["title", "funder", "principal_investigator_id", ("requested_amount", "number")], optional=[("deadline", "date")],
   request={"title": "$body.title", "funder": "$body.funder", "pi_worker_ref": "$body.principal_investigator_id",
            "requested_amount": "$body.requested_amount", "deadline": "$body.deadline"},
   fields={"application_id": "application_ref", "status": "status"})
op("research", "research.submit_ethics_application", "lifecycle.request", "research.ethics_application", "creates", "SubmitEthicsApplication", "POST",
   "/ethics", "Submit an ethics application", "تقديم طلب موافقة أخلاقية",
   "Submits a project's ethics application; refused while another of its applications is under review.",
   required=["project_id", "risk_level", ("involves_human_participants", "boolean")],
   request={"project_ref": "$body.project_id", "risk_level": "$body.risk_level", "involves_human_participants": "$body.involves_human_participants"},
   fields={"ethics_application_id": "ethics_ref", "status": "status"})

# ---- Document Management -----------------------------------------------------------------------------------------
system("dms", B + "dms", "DMS_API_KEY", {"code": "error.code", "message": "error.message"},
       {"style": "cursor", "cursor_param": "$skiptoken", "limit_param": "$top", "next": "nextLink"})
LIB = {"contracts": "Contracts", "invoices": "Invoices", "evidence": "Evidence", "policies": "Policies", "correspondence": "Correspondence"}
DOC = {"document_id": "Id", "title": "Title", "library": {"from": "Library", "codes": inv(LIB)}, "content_type": "ContentType",
       "file_name": "FileName", "path": "FileRef", "mime_type": "MimeType", "size_bytes": "SizeBytes", "owner": "Owner",
       "classification": {"from": "Classification", "codes": {"Internal": "internal", "Confidential": "confidential", "Restricted": "restricted"}},
       "related_reference": "RelatedRef", "language": "Language", "created_at": "Created", "modified_at": "Modified", "version": "Version"}
op("dms", "documents.search_documents", "registry.query", "documents.document", "none", "SearchDocuments", "GET", "/items",
   "Search documents", "البحث في المستندات", "Official documents by library, type, related reference or title.",
   optional=["library", "content_type", "related_reference", "title"],
   query={"Library": {"from": "$body.library", "codes": LIB}, "ContentType": "$body.content_type", "RelatedRef": "$body.related_reference", "Title": "$body.title"},
   fields=DOC, items="value")
op("dms", "documents.get_document", "registry.read", "documents.document", "none", "GetDocument", "GET", "/items/{Id}",
   "Get a document", "عرض مستند", "One official document with its text, where the system holds it.", params=["document_id"],
   path_params={"Id": "$params.document_id"}, fields=dict(DOC, text="Text"))
op("dms", "documents.get_document_metadata", "registry.read", "documents.document", "none", "GetDocumentMetadata", "GET", "/items/{Id}/properties",
   "Get a document's metadata", "عرض بيانات المستند الوصفية", "A document's properties without its content.", params=["document_id"],
   path_params={"Id": "$params.document_id"}, fields=DOC)
op("dms", "documents.store_document", "registry.write", "documents.document", "creates", "StoreDocument", "POST", "/items",
   "Store a document", "حفظ مستند", "Files a document in one of the institution's libraries; refused if a file of that name is already there.",
   required=["title", "library", "content_type", "file_name"], optional=["related_reference", "classification", "language", "text"],
   request={"Title": "$body.title", "Library": {"from": "$body.library", "codes": LIB}, "ContentType": "$body.content_type",
            "FileName": "$body.file_name", "RelatedRef": "$body.related_reference",
            "Classification": {"from": "$body.classification", "codes": {"internal": "Internal", "confidential": "Confidential", "restricted": "Restricted"}},
            "Language": "$body.language", "Text": "$body.text"},
   fields={"document_id": "Id", "version": "Version"})

# ---- Facilities & IT ---------------------------------------------------------------------------------------------
system("facilities", B + "facilities", "FACILITIES_API_KEY", {"code": "error.detail", "message": "error.message"},
       {"style": "offset", "offset_param": "sysparm_offset", "limit_param": "sysparm_limit", "next": "next_offset"}, item="result")
TST = {"1": "new", "2": "in_progress", "3": "on_hold", "6": "resolved", "7": "closed"}
TICKET = {"ticket_id": "number", "type": "ticket_type", "summary": "short_description", "category": "category", "location": "location",
          "requested_by": "caller_ref", "assigned_group": "assignment_group", "priority": "priority", "status": {"from": "state", "codes": TST},
          "opened_at": {"from": "opened_at", "date": "%Y-%m-%d %H:%M:%S"}}
op("facilities", "facilities.get_asset", "registry.read", "facilities.asset", "none", "GetAsset", "GET", "/assets/{asset_tag}",
   "Get an asset", "عرض أصل", "An asset: category, model, who has it, where and its status.", params=["asset_id"],
   path_params={"asset_tag": "$params.asset_id"},
   fields={"asset_id": "asset_tag", "category": "category", "model": "model", "assigned_to": "assigned_to", "location": "location",
           "status": {"from": "install_status", "codes": {"1": "in_use", "3": "in_maintenance", "6": "in_stock", "7": "retired"}}})
op("facilities", "facilities.check_room_availability", "registry.query", "facilities.booking", "none", "CheckRoomAvailability", "GET",
   "/rooms/{room_id}/bookings", "Check room availability", "التحقق من توفر قاعة",
   "A room's bookings starting in a time window — none means it is free then.", params=["room_id"], required=[("from", "datetime"), ("to", "datetime")],
   path_params={"room_id": "$params.room_id"}, query={"from": "$body.from", "to": "$body.to"},
   fields={"booking_id": "booking_id", "room_id": "room_id", "start": "start", "end": "end", "booked_for": "booked_for", "purpose": "purpose"},
   items="result")
op("facilities", "facilities.get_ticket", "registry.read", "facilities.ticket", "none", "GetTicket", "GET", "/tickets/{number}",
   "Get a service ticket", "عرض تذكرة خدمة", "A maintenance or IT ticket and its status.", params=["ticket_id"],
   path_params={"number": "$params.ticket_id"}, fields=TICKET)
op("facilities", "facilities.create_maintenance_request", "lifecycle.request", "facilities.ticket", "creates", "CreateMaintenanceRequest", "POST",
   "/tickets/maintenance", "Create a maintenance request", "إنشاء طلب صيانة", "Opens a maintenance ticket for a location.",
   required=["summary", "category", "location", "requested_by"], optional=["description", ("priority", "integer")],
   request={"short_description": "$body.summary", "category": "$body.category", "location": "$body.location", "caller_ref": "$body.requested_by",
            "description": "$body.description", "priority": "$body.priority"}, fields=TICKET)
op("facilities", "facilities.create_it_service_request", "lifecycle.request", "facilities.ticket", "creates", "CreateITServiceRequest", "POST",
   "/tickets/it", "Create an IT service request", "إنشاء طلب خدمة تقنية", "Opens an IT service ticket.",
   required=["summary", "category", "requested_by"], optional=["description", "location", ("priority", "integer")],
   request={"short_description": "$body.summary", "category": "$body.category", "location": "$body.location", "caller_ref": "$body.requested_by",
            "description": "$body.description", "priority": "$body.priority"}, fields=TICKET)
op("facilities", "facilities.book_room", "registry.write", "facilities.booking", "creates", "BookRoom", "POST", "/rooms/{room_id}/bookings",
   "Book a room", "حجز قاعة", "Books a room; refused if it clashes with an existing booking or the room cannot be booked.",
   params=["room_id"], required=[("start", "datetime"), ("end", "datetime"), "booked_for"], optional=["purpose"],
   path_params={"room_id": "$params.room_id"},
   request={"start": "$body.start", "end": "$body.end", "booked_for": "$body.booked_for", "purpose": "$body.purpose"},
   fields={"booking_id": "booking_id", "room_id": "room_id", "start": "start", "end": "end"})
op("facilities", "facilities.provision_it_account", "lifecycle.request", "facilities.it_account", "creates", "ProvisionITAccount", "POST",
   "/it-accounts", "Provision an IT account", "إنشاء حساب تقني",
   "Asks IT to create a person's account. Accepted now and finished (or failed) later; asking again for the same person changes nothing.",
   required=["person_id", "first_name", "last_name", "account_type"], optional=["groups"],
   request={"person_ref": "$body.person_id", "first_name": "$body.first_name", "last_name": "$body.last_name",
            "account_type": "$body.account_type", "groups": "$body.groups"},
   fields={"request_id": "request_number", "person_id": "person_ref", "user_name": "user_name",
           "status": {"from": "stage", "codes": {"requested": "pending", "active": "active", "failed": "failed"}}, "reason": "failure_reason"},
   completion={"when_status": [202], "reference": "result.request_number", "poll": {"method": "GET", "path": "/it-accounts/{ref}"},
               "field": "result.stage", "done": ["active"], "failed": ["failed"], "reason": "result.failure_reason", "every_s": 60, "max_s": 3600})

# ---- Library -----------------------------------------------------------------------------------------------------
system("library", B + "library", "LIBRARY_API_KEY",
       {"code": "errorList.error.errorCode", "message": "errorList.error.errorMessage", "outcomes": {"401153": "conflict", "401652": "not_found"}},
       {"style": "offset", "offset_param": "offset", "limit_param": "limit", "total": "total_record_count"})
LANG = {"eng": "en", "ara": "ar"}
op("library", "library.search_catalogue", "registry.query", "library.title", "none", "SearchCatalogue", "GET", "/bibs",
   "Search the library catalogue", "البحث في فهرس المكتبة", "Titles by words in the title or author, type or language.",
   optional=["title", "author", "resource_type", "language"],
   query={"title": "$body.title", "author": "$body.author", "resource_type": "$body.resource_type", "language": {"from": "$body.language", "codes": inv(LANG)}},
   fields={"title_id": "mms_id", "title": "title", "author": "author", "isbn": "isbn", "year": "publication_year",
           "resource_type": "resource_type", "language": {"from": "language", "codes": LANG}}, items="bib")
op("library", "library.get_resource_availability", "registry.query", "library.item", "none", "GetResourceAvailability", "GET", "/bibs/{mms_id}/items",
   "Get a title's availability", "عرض توفر عنوان", "The copies of a title, where they are and whether each is available.",
   params=["title_id"], path_params={"mms_id": "$params.title_id"},
   fields={"barcode": "barcode", "location": "location", "call_number": "call_number",
           "status": {"from": "item_status", "codes": {"AVL": "available", "LOAN": "on_loan", "MISS": "missing", "PROC": "in_process"}}}, items="item")
op("library", "library.get_borrowing_record", "registry.query", "library.loan", "none", "GetBorrowingRecord", "GET", "/users/{user_primary_id}/loans",
   "Get a borrowing record", "عرض سجل الاستعارة", "A patron's loans and whether any are overdue.", params=["patron_id"],
   path_params={"user_primary_id": "$params.patron_id"},
   fields={"loan_id": "loan_id", "barcode": "barcode", "loaned_on": "loan_date", "due_on": "due_date",
           "status": {"from": "loan_status", "codes": {"ACTIVE": "active", "OVERDUE": "overdue"}}}, items="item_loan")
op("library", "library.get_fees", "registry.query", "library.fee", "none", "GetFees", "GET", "/users/{user_primary_id}/fees",
   "Get library fines", "عرض غرامات المكتبة", "A patron's library fines, open and closed.", params=["patron_id"],
   path_params={"user_primary_id": "$params.patron_id"},
   fields={"fee_id": "fee_id", "type": {"from": "type", "codes": {"OVERDUEFINE": "overdue_fine"}}, "balance": "balance",
           "status": {"from": "status", "codes": {"ACTIVE": "open", "CLOSED": "closed"}}}, items="fee")
op("library", "library.place_hold", "lifecycle.request", "library.hold", "creates", "PlaceHold", "POST", "/users/{user_primary_id}/requests",
   "Place a hold", "حجز عنوان", "Reserves a title for a patron; refused while the patron has open fines.",
   params=["patron_id"], required=["title_id", "pickup_location"], path_params={"user_primary_id": "$params.patron_id"},
   request={"mms_id": "$body.title_id", "pickup_location": {"from": "$body.pickup_location", "codes": {"main": "MAIN", "science": "SCIENCE", "engineering": "ENGINEERING"}}},
   fields={"request_id": "request_id", "title_id": "mms_id", "status": {"from": "request_status", "codes": {"NOT_STARTED": "requested"}}})


def main():
    for m in SYSTEMS.values():
        m.pop("_item", None)
    import sys as _s
    _s.path.insert(0, os.path.dirname(HERE)); import run as _run       # the SIS keeps its 0.2.0 mapping (catalogue
    sis = json.loads(json.dumps(_run.MAPPINGS["sis"])); sis["secret"] = "SOURCE_API_KEY"   # names; the control case)
    SYSTEMS["sis"] = sis
    with open(os.path.join(HERE, "catalogue.json"), "w") as f:
        json.dump(CAT, f, indent=1, ensure_ascii=False)
    with open(os.path.join(HERE, "bindings.json"), "w") as f:
        json.dump(BIND, f, indent=1, ensure_ascii=False)
    with open(os.path.join(HERE, "simulated-systems.json"), "w") as f:
        json.dump({"systems": list(SYSTEMS.values())}, f, indent=1, ensure_ascii=False)
    # One mapping per ENVIRONMENT (owner 2026-12-07): each points the nine systems at ITS OWN simulator instance
    # (sim-systems SIM_INSTANCES, /<instance>/<system>) so tests in one environment never change another's data.
    # The SIS stays on the shared default instance (record-sync reads it). Production gets the real systems' mapping.
    for env in ENVIRONMENTS:
        sysl = []
        for m in SYSTEMS.values():
            m2 = json.loads(json.dumps(m))
            if m2["system"] != "sis":
                m2["source_url"] = m2["source_url"].replace(B, B + env + "/", 1)
            sysl.append(m2)
        with open(os.path.join(HERE, "simulated-systems.%s.json" % env), "w") as f:
            json.dump({"systems": sysl}, f, indent=1, ensure_ascii=False)
    names = [c["name"] for c in CAT]
    assert len(names) == len(set(names)), "duplicate catalogue names"
    print("catalogue %d operations · bindings %d · %d systems" % (len(CAT), len(BIND), len(SYSTEMS)))


if __name__ == "__main__":
    main()
